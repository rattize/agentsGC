"""Isolated observations of the audited implementation before remediation."""

from __future__ import annotations

import asyncio
import errno
import os
import sys
from pathlib import Path

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress
from studio.storage import objects as storage
from tests.integration.support import GPU_IMAGE_MODELS, OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png
from tests.integration.test_recheck13_regressions import _install_fsync_gate


async def test_ae01_cancel_while_native_permit_sync_is_pending_still_sends_grant(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    hold, syncing, resume_sync, _ = _install_fsync_gate(store)
    stopping = asyncio.Event()
    grants = []
    original_stop = store.stop_native_async
    original_write = storage._write_all

    async def observe_stop(fence):
        stopping.set()
        await original_stop(fence)

    def observe_write(fd, data):
        if data == b"L":
            grants.append(stopping.is_set())
        return original_write(fd, data)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(store, "stop_native_async", observe_stop)
    monkeypatch.setattr(storage, "_write_all", observe_write)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold)
        job = await _submit_async(api, "ae01-cancel-during-permit")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(syncing.wait, 5)
            assert not grants
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code in (200, 202) and response.json()["state"] == "CANCELLING"
            await core.dispatcher.tick()
            await asyncio.wait_for(stopping.wait(), 2)
            assert not grants
        finally:
            resume_sync.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and not final["artifact_ids"]
        assert grants == [True]
        assert not list(store.native_dir.iterdir()) and store.reserved_bytes == 0
        print("REST CANCELLING and native stop observed before fsync release; grant sent afterwards")


async def test_ae02_observation_error_latches_gpu_gate_on_unrelated_upload(tmp_path, monkeypatch):
    app = _build_app(tmp_path, config=base_config(models=GPU_IMAGE_MODELS))
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    original_status = core.runtime.status
    original_unlink = os.unlink
    blocked = True
    calls = 0

    async def observe():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("fixture status read failure")
        return await original_status()

    def unlink(path, *, dir_fd=None):
        if blocked and Path(path).parent == store.incoming_dir:
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return original_unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(core.runtime, "status", observe)
        monkeypatch.setattr(os, "unlink", unlink)
        assert (await _upload_png(api, "ae02-upload")).status_code == 201
        pending, = core.store_io.pending_cleanup
        assert pending.startswith("assets:import:")
        job = await _submit_async(api, "ae02-waits-for-gpu")
        for _ in range(4):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert calls == 4 and (await original_status())["state"] == "IDLE"
        assert not core.dispatcher._quarantined_jobs and not store.native_active
        assert core.jobs.free_slots("gpu") == ["gpu:0"]
        assert core.jobs.state_of(job) == "QUEUED"
        assert core.dispatcher._gpu_quarantined
        blocked = False
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert (await _wait_terminal_async(api, job))["state"] == "SUCCEEDED"
        print("one failed status read; three healthy IDLE observations; empty gpu:0 unused until upload cleanup")
