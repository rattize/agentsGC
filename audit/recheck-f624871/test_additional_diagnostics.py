"""Local diagnostic assertions for defects observed at f624871."""

from __future__ import annotations

import asyncio
import errno
import os
import threading
import time
from pathlib import Path

from tests.integration.support import OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    PNG_79,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)


async def _upload(api, key):
    return await api.post(
        "/v1/assets",
        params={"project_id": "demo", "filename": f"{key}.png"},
        headers={**OPERATOR, "Content-Type": "application/octet-stream", "Idempotency-Key": key},
        content=PNG_79,
    )


async def test_ac03_upload_sync_stalls_the_event_loop(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    incoming = app.state.container.objects.incoming_dir
    fsync = os.fsync
    loop = asyncio.get_running_loop()
    observed = asyncio.Future()
    loop_thread = threading.get_ident()

    def capture_delay(started):
        observed.set_result(time.monotonic() - started)

    def hold_upload_sync(fd):
        if Path(os.readlink(f"/proc/self/fd/{fd}")).parent == incoming:
            assert threading.get_ident() == loop_thread
            loop.call_soon_threadsafe(capture_delay, time.monotonic())
            time.sleep(0.35)
        return fsync(fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold_upload_sync)
        response = await _upload(api, "ac03-upload")
        assert response.status_code == 201, response.text
        delay = await asyncio.wait_for(observed, 1)
        assert delay >= 0.30
        print(f"incoming fsync ran on the event loop; ready callback delayed by {delay:.3f}s")


async def test_ac04_failed_upload_unlink_leaves_live_capacity_charged(tmp_path, monkeypatch):
    cap = 3 * len(PNG_79) + 1
    app = _build_app(tmp_path, config=base_config(limits={"store_bytes": cap, "reserve_bytes": 1}))
    core = app.state.container
    store = core.objects
    unlink = os.unlink
    failed = False

    def fail_once(path, *, dir_fd=None):
        nonlocal failed
        if not failed and Path(path).parent == store.incoming_dir:
            failed = True
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "unlink", fail_once)
        first = await _upload(api, "ac04-first")
        assert first.status_code == 201, first.text
        asset = await api.get(first.headers["Location"], headers=OPERATOR)
        assert asset.status_code == 200
        assert failed
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        retained, = store.incoming_dir.iterdir()
        assert retained.stat().st_size == len(PNG_79)
        assert not core.store_io.pending_cleanup and store.reserved_bytes == 0
        second = await _upload(api, "ac04-second")
        assert second.status_code == 503 and second.json()["code"] == "DISK_FULL", second.text
        store.discard_upload(retained)
        third = await _upload(api, "ac04-third")
        assert third.status_code == 201, third.text
        print(f"upload=201, leftover={len(PNG_79)} B, next upload=503 DISK_FULL, manual cleanup then 201")


async def test_ac05_cpu_preparation_wait_serializes_independent_cpu_slot(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    entered, release = threading.Event(), threading.Event()
    build_plan = core.jobs.build_plan
    held_job = None

    def hold_first_plan(claim):
        if claim.job_id == held_job:
            entered.set()
            assert release.wait(5)
        return build_plan(claim)

    monkeypatch.setattr(core.jobs, "build_plan", hold_first_plan)
    async with app.router.lifespan_context(app), _client(app) as api:
        held_job = await _submit_async(api, "ac05-first")
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            following = await _submit_async(api, "ac05-second")
            await asyncio.sleep(0.2)
            first = await api.get(f"/v1/jobs/{held_job}", headers=OPERATOR)
            second = await api.get(f"/v1/jobs/{following}", headers=OPERATOR)
            assert first.json()["state"] == "PREPARING"
            assert second.json()["state"] == "QUEUED"
            assert core.jobs.free_slots("cpu") == ["cpu:1"]
        finally:
            release.set()
        assert (await _wait_terminal_async(api, following))["state"] == "SUCCEEDED"
        print("CPU prep held for 0.20s: first=PREPARING, second=QUEUED, cpu:1 free; second succeeded after release")
