"""Independent audit observations using disposable fixtures only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.core.container import Container
from tests.backends.test_native_worker_budget import _store
from tests.core.fakes import FakeRuntime, build_container
from tests.core.test_dispatch import _submit
from tests.integration.support import OPERATOR
from tests.integration.test_recheck6_regressions import FRAME_WRITER, _build_app, _client


async def frame_via_linked_directory(root: Path) -> None:
    store = _store(root / "store", 4096)
    fence = "audit-linked-stage"
    staging = store.new_staging(fence)
    sibling = root / "separate-fixture"
    sibling.mkdir()
    (staging / "alias").symlink_to(sibling, target_is_directory=True)
    try:
        process = await spawn_worker(
            staging,
            [
                sys.executable, "-I", "-c", FRAME_WRITER,
                json.dumps([["alias/artifact", "78"]]), "0",
            ],
        )
        assert await asyncio.wait_for(process.wait(), 4) == 0
        assert not store.native_active and store.reserved_bytes == 0
        placed = sibling / "artifact"
        assert placed.read_bytes() == b"x"
        store.cleanup_staging(fence)
        assert placed.read_bytes() == b"x"
        print("framed native output followed a staging directory link; sibling file survives cleanup")
    finally:
        store.cleanup_staging(fence)


async def cancelled_delete_outlives_owner(root: Path) -> None:
    app = _build_app(root)
    core = app.state.container
    successor = Container(core.settings)
    entered, resume, done = (threading.Event() for _ in range(3))
    reclaim = core.objects.reclaim
    evidence = {}

    def held_reclaim(key):
        evidence["path"] = core.objects.object_path(key)
        entered.set()
        assert resume.wait(8)
        try:
            reclaim(key)
        finally:
            done.set()

    core.objects.reclaim = held_reclaim
    try:
        async with app.router.lifespan_context(app), _client(app) as api:
            created = await api.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "sample.png"},
                headers={
                    **OPERATOR,
                    "Content-Type": "application/octet-stream",
                    "Idempotency-Key": "audit-delete-after-handoff",
                },
                content=fixtures.png_checkerboard(),
            )
            assert created.status_code == 201
            deletion = asyncio.create_task(
                api.delete("/v1/assets/" + created.json()["id"], headers=OPERATOR)
            )
            assert await asyncio.to_thread(entered.wait, 3)
            deletion.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await deletion
        successor.acquire_store()
        try:
            assert not core.ownership.owned and successor.ownership.owned
            assert evidence["path"].is_file()
            resume.set()
            assert await asyncio.to_thread(done.wait, 3)
            assert not evidence["path"].exists()
            print("cancelled DELETE: old GC unlinked a tombstoned file after successor acquired flock")
        finally:
            successor.release_store()
    finally:
        resume.set()


async def cancelled_job_waits_for_db(root: Path) -> None:
    runtime = FakeRuntime()
    core = build_container(root, runtime=runtime)
    dispatch = core.dispatcher
    attempted, falsely_unverified = threading.Event(), asyncio.Event()
    finish_cancelled = core.jobs.finish_cancelled
    fail_unverified = dispatch._fail_unverified

    def observe_write(*args):
        attempted.set()
        return finish_cancelled(*args)

    async def observe_unverified(*args):
        falsely_unverified.set()
        return await fail_unverified(*args)

    try:
        job_id = _submit(core, "audit-cancel-busy")
        claim = core.jobs.claim("cpu", "cpu:0")
        assert claim is not None
        core.jobs.request_cancel(core.settings.principal("operator"), job_id)

        # The execution-side cancel completion runs after the (immediately
        # successful) fake Runtime finish, as in Dispatcher._fault.
        with (
            contextlib.closing(sqlite3.connect(core.db.path)) as writer,
            patch.object(core.jobs, "finish_cancelled", observe_write),
            patch.object(dispatch, "_fail_unverified", observe_unverified),
        ):
            writer.execute("BEGIN IMMEDIATE")
            execution = asyncio.create_task(dispatch._finish_cancel(claim, already_stopped=True))
            dispatch._tasks[claim.fence] = execution
            execution.add_done_callback(dispatch._forget(claim.fence))
            assert await asyncio.to_thread(attempted.wait, 2)
            assert runtime.finish_calls == [(claim.fence, False)]
            cancelling = asyncio.create_task(dispatch._cancel_job(job_id, claim.fence))
            await asyncio.wait_for(falsely_unverified.wait(), 15)
            # Keep the writer until the in-flight SQLite attempt expires.
            await asyncio.sleep(0.5)
            writer.rollback()
            await asyncio.wait_for(cancelling, 3)
            await asyncio.gather(execution, return_exceptions=True)
        final = core.jobs.public(job_id)
        assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert "cpu:0" not in core.jobs.free_slots("cpu")
        print("clean Runtime stop plus SQLite-only delay: cancellation became FAILED/CLEANUP_UNVERIFIED")
    finally:
        await dispatch.close()
        core.close()


async def main() -> None:
    for check in (frame_via_linked_directory, cancelled_delete_outlives_owner, cancelled_job_waits_for_db):
        with TemporaryDirectory(prefix="creation-audit-8a3903f-") as directory:
            await check(Path(directory))


if __name__ == "__main__":
    asyncio.run(main())
