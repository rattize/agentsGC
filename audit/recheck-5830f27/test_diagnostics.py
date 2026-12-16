"""Observe the audited implementation's native cancellation and I/O boundaries."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress
from studio.storage import objects as storage
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import (
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _wait_until
from tests.integration.test_recheck13_regressions import _install_fsync_gate

CHILD_MARKER = """
import sys, time
from pathlib import Path
Path(sys.argv[1]).touch()
time.sleep(30)
"""


async def test_af01_persisted_cancel_does_not_reach_pending_native_grant(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    core.dispatcher.tick_seconds = 0.02
    marker = tmp_path / "af01-child.started"
    hold_sync, entered_sync, release_sync, _ = _install_fsync_gate(store)
    grants = []
    original_write = storage._write_all
    before_poll, release_poll = asyncio.Event(), asyncio.Event()
    pause_poll = False
    original_expiry = core.dispatcher._expire_wait_deadlines

    def observe_grant(fd, data):
        if data == b"L":
            grants.append(data)
        return original_write(fd, data)

    async def hold_poll():
        if pause_poll:
            before_poll.set()
            await release_poll.wait()
        return await original_expiry()

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)]
        )
        await worker.wait()
        raise AssertionError("the worker should be cancelled")

    monkeypatch.setattr(core.dispatcher, "_expire_wait_deadlines", hold_poll)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    monkeypatch.setattr(storage, "_write_all", observe_grant)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold_sync)
        job = await _submit_async(api, "af01-cancel-commit-before-grant")
        try:
            assert await asyncio.to_thread(entered_sync.wait, 5)
            pause_poll = True
            await asyncio.wait_for(before_poll.wait(), 5)
            cancelled = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert cancelled.status_code == 200 and cancelled.json()["state"] == "CANCELLING"
            assert not grants and not marker.exists()
            release_sync.set()
            await _wait_until(marker.exists)
            assert grants == [b"L"] and core.jobs.state_of(job) == "CANCELLING"
            print("REST cancellation committed first; late grant and real child start while CANCELLING")
        finally:
            release_sync.set()
            release_poll.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert not list(store.native_dir.iterdir()) and store.reserved_bytes == 0


async def test_af02_native_reservation_scans_storage_on_event_loop(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    walk = store._tree_bytes
    ordinary_run = core.adapters["mock"].run
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    delay = loop.create_future()
    saw_walk = False

    def sample(started):
        delay.set_result(time.monotonic() - started)

    def hold_walk(path):
        nonlocal saw_walk
        if not saw_walk and path.parent == store.staging_dir:
            saw_walk = True
            assert threading.get_ident() == loop_thread
            loop.call_soon(sample, time.monotonic())
            time.sleep(0.35)
        return walk(path)

    async def run(plan, emit):
        worker = await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        assert await worker.wait() == 0
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(store, "_tree_bytes", hold_walk)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "af02-reservation-walk")
        assert (await _wait_terminal_async(api, job))["state"] == "SUCCEEDED"
        lag = await asyncio.wait_for(delay, 1)
        assert lag >= 0.30
        print(f"native reservation's staging scan ran on event loop; callback delayed {lag:.3f}s")
