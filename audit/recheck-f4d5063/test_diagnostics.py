"""Observe recovery and scheduling defects in the audited implementation."""

from __future__ import annotations

import asyncio
import errno
import os
import sys
import threading
import time
from pathlib import Path

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from tests.integration.support import GPU_IMAGE_MODELS, OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    PNG_79,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png


async def test_ad01_upload_cleanup_is_forgotten_at_restart(tmp_path, monkeypatch):
    config = base_config(limits={"store_bytes": 3 * len(PNG_79) + 1, "reserve_bytes": 1})
    first = _build_app(tmp_path, config=config)
    store = first.state.container.objects
    real_unlink = os.unlink
    blocked = True
    attempts = []

    def fail_incoming(path, *, dir_fd=None):
        if blocked and Path(path).parent == store.incoming_dir:
            attempts.append(Path(path))
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", fail_incoming)
    async with first.router.lifespan_context(first), _client(first) as api:
        response = await _upload_png(api, "ad01-incoming")
        assert response.status_code == 201
        asset_url = response.headers["Location"]
        retained, = store.incoming_dir.iterdir()
        assert first.state.container.store_io.pending_cleanup

    previous_attempts = len(attempts)
    successor = _build_app(tmp_path, config=config)
    core = successor.state.container
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        assert len(attempts) > previous_attempts and attempts[-1] == retained
        quarantined = core.objects.quarantine_dir / retained.name
        assert not core.store_io.pending_cleanup and not retained.exists()
        assert quarantined.stat().st_size == len(PNG_79)
        blocked = False
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert core.objects.usage() == 2 * len(PNG_79)
        assert quarantined.exists()
        response = await _upload_png(api, "ad01-after-restart")
        assert response.status_code == 503 and response.json()["code"] == "DISK_FULL"
        assert (await api.get(asset_url, headers=OPERATOR)).status_code == 200
        quarantined.unlink()
        assert (await _upload_png(api, "ad01-after-restart")).status_code == 201
        print("startup unlink failed; 79 B moved to quarantine; upload 503 until manual cleanup")


async def test_ad02_upload_cleanup_holds_recovered_gpu_slot(tmp_path, monkeypatch):
    app = _build_app(tmp_path, config=base_config(models=GPU_IMAGE_MODELS))
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    original_run = core.adapters["mock"].run
    real_unlink = os.unlink
    blocked = True
    first_run = True

    def fail_unlink(path, *, dir_fd=None):
        if blocked and Path(path).parent == store.incoming_dir:
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    async def fail_first(plan, emit):
        nonlocal first_run
        if first_run:
            first_run = False
            raise RuntimeFault("CLEANUP_UNVERIFIED", "fixture recovery fault")
        return await original_run(plan, emit)

    monkeypatch.setattr(core.adapters["mock"], "run", fail_first)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "unlink", fail_unlink)
        assert (await _upload_png(api, "ad02-upload")).status_code == 201
        broken = await _submit_async(api, "ad02-first-gpu")
        await core.dispatcher.tick()
        failure = await _wait_terminal_async(api, broken)
        assert failure["state"] == "FAILED" and failure["error"]["code"] == "CLEANUP_UNVERIFIED"
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert (await core.runtime.status())["state"] == "IDLE"
        assert not store.native_active and not list(store.staging_dir.iterdir())
        following = await _submit_async(api, "ad02-gpu-following")
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        key, = core.store_io.pending_cleanup
        assert key.startswith("assets:import:")
        assert core.jobs.free_slots("gpu") == [] and core.jobs.state_of(following) == "QUEUED"
        blocked = False
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert (await _wait_terminal_async(api, following))["state"] == "SUCCEEDED"
        print("runtime IDLE, own staging clean; unrelated upload retry held gpu:0 until unlink succeeded")


async def test_ad03_successful_uploads_retain_unbounded_cleanup_history(tmp_path):
    count = 120
    app = _build_app(tmp_path, config=base_config(limits={"import_per_minute": count + 1}))
    core = app.state.container
    tracker = core.store_io
    async with app.router.lifespan_context(app), _client(app) as api:
        for index in range(count):
            response = await _upload_png(api, f"ad03-upload-{index}")
            assert response.status_code == 201
        assert await tracker.wait(5)
        assert not tracker.pending_cleanup and tracker.inflight == 0
        assert not list(core.objects.incoming_dir.iterdir())
        assert len(tracker._cleanup_generation) == len(tracker._last_cleanup_result) == count
        print(f"{count} successful uploads; zero pending; {count} retained keys in each cleanup map")


async def test_ad04_native_lease_fsync_stalls_event_loop(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    fsync = os.fsync
    loop = asyncio.get_running_loop()
    delay = loop.create_future()
    loop_thread = threading.get_ident()

    def record(started):
        delay.set_result(time.monotonic() - started)

    def hold_fsync(fd):
        target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if target.parent == core.objects.native_dir and (target / ".permitted").exists() and not delay.done():
            assert threading.get_ident() == loop_thread
            loop.call_soon_threadsafe(record, time.monotonic())
            time.sleep(0.35)
        return fsync(fd)

    async def run(plan, emit):
        worker = await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        assert await worker.wait() == 0
        return await original_run(plan, emit)

    original_run = core.adapters["mock"].run
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold_fsync)
        job = await _submit_async(api, "ad04-lease-sync")
        assert (await _wait_terminal_async(api, job))["state"] == "SUCCEEDED"
        lag = await asyncio.wait_for(delay, 1)
        assert lag >= 0.30
        print(f"native launch permission directory fsync delayed a ready callback by {lag:.3f}s")
