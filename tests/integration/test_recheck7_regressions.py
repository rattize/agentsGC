"""Regression tests for audit/recheck-8a3903f, using disposable stores."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import stat
import sys
import threading

import pytest

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from tests.core.fakes import FakeRuntime, build_container
from tests.core.test_dispatch import _submit
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import FRAME_WRITER, _build_app, _client


@pytest.mark.parametrize("swap_parent", [False, True], ids=["existing-link", "swap-during-rename"])
async def test_x01_native_placement_rejects_linked_or_swapped_parent(
    tmp_path, monkeypatch, swap_parent
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    sentinel = outside / "untouched"
    sentinel.write_bytes(b"outside")
    sentinel.chmod(0o644)
    displaced = tmp_path / "original-parent"
    swapped = False

    async with app.router.lifespan_context(app):
        staging = store.new_staging("x01-native")
        parent = staging / "parent"
        if swap_parent:
            parent.mkdir()
            place = storage._rename_native_noreplace

            def swap_before_rename(source, destination, name):
                nonlocal swapped
                if not swapped and name == "artifact":
                    parent.rename(displaced)
                    parent.symlink_to(outside, target_is_directory=True)
                    swapped = True
                return place(source, destination, name)

            monkeypatch.setattr(storage, "_rename_native_noreplace", swap_before_rename)
        else:
            parent.symlink_to(outside, target_is_directory=True)

        worker = await spawn_worker(
            staging, [sys.executable, "-I", "-c", FRAME_WRITER,
                      json.dumps([["parent/artifact", "78"]]), "0"],
        )
        with pytest.raises(RuntimeFault) as fault:
            await asyncio.wait_for(worker.wait(), 5)
        assert fault.value.code == "ARTIFACT_INVALID"
        assert swapped is swap_parent
        assert not staging.exists()
        assert not list(store.native_dir.iterdir())
        assert not store.native_active and store.reserved_bytes == 0
        if swap_parent:
            assert not list(displaced.iterdir())

    assert list(outside.iterdir()) == [sentinel]
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert stat.S_IMODE(sentinel.stat().st_mode) == 0o644
    assert sentinel.read_bytes() == b"outside"


async def _import_png(api):
    response = await api.post(
        "/v1/assets", params={"project_id": "demo", "filename": "fixture.png"},
        headers={**OPERATOR, "Content-Type": "application/octet-stream",
                 "Idempotency-Key": "x02-fixture-png"},
        content=fixtures.png_checkerboard(),
    )
    assert response.status_code == 201
    return response.json()["id"]


def _asset_path(core, asset_id):
    with core.db.connect() as connection:
        key = connection.execute(
            "SELECT storage_key FROM assets WHERE id = ?", (asset_id,)
        ).fetchone()["storage_key"]
    return core.objects.object_path(key)


@pytest.mark.parametrize("streaming", [False, True], ids=["delete", "download-end"])
async def test_x02_cancelled_http_reclamation_finishes_before_handoff(
    tmp_path, monkeypatch, streaming
):
    app = _build_app(tmp_path)
    old = app.state.container
    successor = Container(old.settings)
    entered, resume = threading.Event(), threading.Event()
    sending_body = asyncio.Event()
    reclaim_now = old.objects._reclaim_now

    def pause_reclaim(key):
        entered.set()
        assert resume.wait(10)
        reclaim_now(key)

    async def hold_download(scope, receive, send):
        async def send_with_barrier(message):
            if message["type"] == "http.response.body" and message.get("body"):
                sending_body.set()
                await asyncio.Future()
            await send(message)

        await app(scope, receive, send_with_barrier if scope["path"].endswith("/content") else send)

    monkeypatch.setattr(old.objects, "_reclaim_now", pause_reclaim)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    request = closing = None
    try:
        async with _client(hold_download) as api:
            asset_id = await _import_png(api)
            path = _asset_path(old, asset_id)
            url = f"/v1/assets/{asset_id}"
            if streaming:
                request = asyncio.create_task(api.get(url + "/content", headers=OPERATOR))
                await asyncio.wait_for(sending_body.wait(), 3)
                deletion = await api.delete(url, headers=OPERATOR)
                assert deletion.status_code == 204 and path.is_file()
                assert not entered.is_set()
                request.cancel()
            else:
                request = asyncio.create_task(api.delete(url, headers=OPERATOR))
                assert await asyncio.to_thread(entered.wait, 3)
                request.cancel()

            with pytest.raises(asyncio.CancelledError):
                await request
            assert await asyncio.to_thread(entered.wait, 3)
            hidden = await api.get(url, headers=OPERATOR)
            assert hidden.status_code == 404 and path.is_file()

            closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.1)
            assert not closing.done()
            with pytest.raises(StoreLocked):
                successor.acquire_store()
            assert old.ownership.owned and path.is_file()
            resume.set()
            await asyncio.wait_for(asyncio.shield(closing), 5)

        successor.acquire_store()
        assert not old.ownership.owned and successor.ownership.owned
        assert not path.exists()
    finally:
        resume.set()
        if request is not None:
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await closing
        successor.close()


async def test_x02_recovery_owns_tombstoned_bytes_after_old_reader_closes(tmp_path):
    app = _build_app(tmp_path)
    old = app.state.container
    successor = Container(old.settings)
    async with app.router.lifespan_context(app), _client(app) as api:
        asset_id = await _import_png(api)
        info = old.assets.open_content(old.settings.principal("operator"), asset_id)
        deleted = await api.delete(f"/v1/assets/{asset_id}", headers=OPERATOR)
        assert deleted.status_code == 204 and info.path.is_file()
    successor.acquire_store()
    try:
        old.assets.release_content(info)
        assert info.path.is_file()
        assert (old.objects.pending_dir / info.key).is_file()
        successor.start()
        assert not info.path.exists()
        assert not (old.objects.pending_dir / info.key).exists()
    finally:
        successor.close()


async def test_x03_verified_cancel_retries_after_busy_timeout(tmp_path, monkeypatch):
    runtime = FakeRuntime()
    core = build_container(tmp_path, runtime=runtime)
    dispatch = core.dispatcher
    dispatch.cancel_grace_seconds = 0.1
    finish_entered, continue_finish = asyncio.Event(), asyncio.Event()
    write_attempted, writer_busy = threading.Event(), threading.Event()
    finish = runtime.finish
    finish_cancelled = core.jobs.finish_cancelled

    async def pause_at_verified_finish(fence, keep_warm):
        await finish(fence, keep_warm)
        if not keep_warm:
            finish_entered.set()
            await continue_finish.wait()

    def observe_write(*args):
        write_attempted.set()
        try:
            return finish_cancelled(*args)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            writer_busy.set()
            raise

    monkeypatch.setattr(runtime, "finish", pause_at_verified_finish)
    monkeypatch.setattr(core.jobs, "finish_cancelled", observe_write)
    job = _submit(core, "x03-contended-cancel")
    runtime.script(job, hold_at="RUNNING")
    try:
        await dispatch.tick()
        await asyncio.wait_for(runtime.wait_paused(job), 3)
        core.jobs.request_cancel(core.settings.principal("operator"), job)
        dispatch._start_cancellations()
        await asyncio.wait_for(finish_entered.wait(), 3)
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            continue_finish.set()
            assert await asyncio.to_thread(write_attempted.wait, 3)
            assert await asyncio.to_thread(writer_busy.wait, 8)
            assert core.jobs.public(job)["state"] == "CANCELLING"
            assert not dispatch._gpu_quarantined
            assert "cpu:0" not in core.jobs.free_slots("cpu")
            writer.rollback()
        await asyncio.wait_for(dispatch.drain(), 5)
        completed = core.jobs.public(job)
        assert completed["state"] == "CANCELLED"
        assert completed["artifact_ids"] == []
        assert "cpu:0" in core.jobs.free_slots("cpu")
        assert not dispatch._gpu_quarantined
    finally:
        continue_finish.set()
        await dispatch.close()
        core.close()


async def test_x03_stop_grace_still_applies_to_running_worker(tmp_path, monkeypatch):
    runtime = FakeRuntime()
    core = build_container(tmp_path, runtime=runtime)
    dispatch = core.dispatcher
    dispatch.cancel_grace_seconds = 0.1
    running = asyncio.Event()

    async def stuck_in_execute(_plan, _emit):
        running.set()
        await asyncio.Future()

    monkeypatch.setattr(runtime, "execute", stuck_in_execute)
    job = _submit(core, "x03-worker-stop-timeout")
    try:
        await dispatch.tick()
        await asyncio.wait_for(running.wait(), 3)
        core.jobs.request_cancel(core.settings.principal("operator"), job)
        dispatch._start_cancellations()
        await asyncio.wait_for(dispatch.drain(), 5)
        failed = core.jobs.public(job)
        assert failed["state"] == "FAILED" and failed["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert failed["artifact_ids"] == []
        assert dispatch._gpu_quarantined
        assert "cpu:0" not in core.jobs.free_slots("cpu")
    finally:
        await dispatch.close()
        core.close()
