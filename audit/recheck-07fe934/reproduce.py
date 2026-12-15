"""Audit checks confined to temporary stores and local fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from tests.core.fakes import FakeRuntime, build_container
from tests.core.test_dispatch import _submit
from tests.integration.test_recheck5_regressions import FRAME_WRITER, _build_app, _client
from tests.integration.support import OPERATOR
from tests.integration.test_recheck7_regressions import _asset_path, _import_png

from studio.core.container import Container
from studio.core.storelock import StoreLocked


async def earlier_file_survives_failed_placement(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    displaced = root / "displaced"
    replace = os.replace
    swapped = False

    async with app.router.lifespan_context(app):
        staging = store.new_staging("audit-native-batch")
        parent = staging / "parent"
        parent.mkdir()

        def replace_at_second_frame(source, target, **kwargs):
            nonlocal swapped
            if target == "second" and kwargs.get("dst_dir_fd") is not None and not swapped:
                assert (parent / "first").read_bytes() == b"x"
                parent.rename(displaced)
                parent.mkdir()
                swapped = True
            return replace(source, target, **kwargs)

        with patch.object(os, "replace", replace_at_second_frame):
            worker = await spawn_worker(
                staging,
                [
                    sys.executable, "-I", "-c", FRAME_WRITER,
                    json.dumps([["parent/first", "78"], ["parent/second", "79"]]), "0",
                ],
            )
            try:
                await asyncio.wait_for(worker.wait(), 5)
            except RuntimeFault as exc:
                assert exc.code == "ARTIFACT_INVALID"
            else:
                raise AssertionError("the directory change should reject the output")
        assert swapped
        assert not staging.exists() and store.reserved_bytes == 0
        assert sorted(path.name for path in displaced.iterdir()) == ["first"]
        assert (displaced / "first").read_bytes() == b"x"
        print("native batch: second frame rejected; first frame left outside staging after cleanup")


async def recovery_loses_concurrent_slot(root: Path) -> None:
    runtime = FakeRuntime()
    core = build_container(root, runtime=runtime)
    dispatcher = core.dispatcher
    entered, resume = threading.Event(), threading.Event()
    audit = core.jobs.audit

    def hold_recovery_audit(kind, **kwargs):
        if kind == "gpu_recovered" and not entered.is_set():
            entered.set()
            assert resume.wait(5)
        return audit(kind, **kwargs)

    recovery = None
    try:
        first = _submit(core, "audit-recovery-first")
        second = _submit(core, "audit-recovery-second")
        older = core.jobs.claim("cpu", "cpu:0")
        newer = core.jobs.claim("cpu", "cpu:1")
        assert older is not None and older.job_id == first
        assert newer is not None and newer.job_id == second
        await dispatcher._fail_unverified(first, older.fence, "Fixture stop not yet verified")
        assert (await runtime.status())["state"] == "IDLE"

        with patch.object(core.jobs, "audit", hold_recovery_audit):
            recovery = asyncio.create_task(dispatcher._refresh_gpu_gate())
            assert await asyncio.to_thread(entered.wait, 3)
            assert core.jobs.free_slots("cpu") == ["cpu:0"]
            await dispatcher._fail_unverified(second, newer.fence, "Fixture stop not yet verified")
            assert second in dispatcher._quarantined_jobs
            resume.set()
            await recovery

        for _ in range(3):
            await dispatcher.tick()
            await dispatcher.drain()
        assert core.jobs.public(second)["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert not dispatcher._gpu_quarantined and not dispatcher._quarantined_jobs
        assert core.jobs.free_slots("cpu") == ["cpu:0"]
        print("overlapping recovery: second failed job remains in cpu:1 after three ticks")
    finally:
        resume.set()
        if recovery is not None:
            await asyncio.gather(recovery, return_exceptions=True)
        await dispatcher.close()
        core.close()


async def cancelled_read_drains_before_handoff(root: Path) -> None:
    app = _build_app(root)
    old = app.state.container
    successor = Container(old.settings)
    entered, resume = threading.Event(), threading.Event()
    pread = os.pread
    request = closing = None

    def hold_read(fd, amount, offset):
        entered.set()
        assert resume.wait(8)
        return pread(fd, amount, offset)

    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    try:
        async with _client(app) as api:
            asset = await _import_png(api)
            path = _asset_path(old, asset)
            url = f"/v1/assets/{asset}"
            with patch.object(os, "pread", hold_read):
                request = asyncio.create_task(api.get(url + "/content", headers=OPERATOR))
                assert await asyncio.to_thread(entered.wait, 3)
                assert (await api.delete(url, headers=OPERATOR)).status_code == 204
                assert path.is_file()
                request.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await request
                closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await asyncio.sleep(0.1)
                assert not closing.done()
                try:
                    successor.acquire_store()
                except StoreLocked:
                    pass
                else:
                    raise AssertionError("handoff occurred before read completion")
                resume.set()
                await asyncio.wait_for(asyncio.shield(closing), 5)
        successor.acquire_store()
        assert not path.exists()
        print("PASS: cancelled download held during pread; handoff followed late reclaim")
    finally:
        resume.set()
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await closing
        successor.close()


async def main() -> None:
    for check in (
        earlier_file_survives_failed_placement,
        recovery_loses_concurrent_slot,
        cancelled_read_drains_before_handoff,
    ):
        with TemporaryDirectory(prefix="creation-audit-07fe934-") as directory:
            await check(Path(directory))


if __name__ == "__main__":
    asyncio.run(main())
