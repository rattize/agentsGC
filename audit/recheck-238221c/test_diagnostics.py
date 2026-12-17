"""Observe cancellation ordering and cross-fence waits in isolated stores."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import sys
import threading
import time

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress, RuntimeFault
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import (
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _wait_until
from tests.integration.test_recheck13_regressions import _install_fsync_gate
from tests.integration.test_recheck14_regressions import CHILD_MARKER, _install_grant_observer


async def test_ag01_rejected_duplicate_launch_clears_winning_cancel(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    hold, entered, resume, _ = _install_fsync_gate(store)
    grants = _install_grant_observer(monkeypatch)
    first_marker = tmp_path / "first.started"
    duplicate_marker = tmp_path / "duplicate.started"

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(first_marker)]
        )
        await worker.wait()
        raise AssertionError("the adapter should be cancelled")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold)
        job = await _submit_async(api, "ag01-duplicate-launch")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200 and response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence) and not grants
            with pytest.raises(RuntimeFault) as fault:
                await asyncio.wait_for(spawn_worker(
                    store.staging_path(fence),
                    [sys.executable, "-I", "-c", CHILD_MARKER, str(duplicate_marker)],
                ), 5)
            assert fault.value.code == "INTERNAL"
            assert not store._native_stop_requested(fence)
            resume.set()
            await _wait_until(first_marker.exists)
            assert grants == [b"L"] and not duplicate_marker.exists()
            assert core.jobs.state_of(job) == "CANCELLING"
            print("same-fence duplicate rejected but erased REST stop; original child started")
        finally:
            resume.set()
            await core.dispatcher.tick()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert not list(store.native_dir.iterdir()) and store.reserved_bytes == 0


async def test_ag02_unrelated_sqlite_cancel_holds_native_grant(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    original_order = store.native_cancel_order
    original_grant = store._grant_native_launch
    cancel_inside = threading.Event()
    grant_entered, grant_left = threading.Event(), threading.Event()
    marker = tmp_path / "other-fence.started"
    hold, permit_entered, permit_resume, _ = _install_fsync_gate(store)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)]
        )
        await worker.wait()
        raise AssertionError("the adapter should be cancelled")

    @contextlib.contextmanager
    def observe_order():
        with original_order():
            cancel_inside.set()
            yield

    def observe_grant(fence, fd):
        grant_entered.set()
        try:
            return original_grant(fence, fd)
        finally:
            grant_left.set()

    monkeypatch.setattr(store, "native_cancel_order", observe_order)
    monkeypatch.setattr(store, "_grant_native_launch", observe_grant)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold)
        native = await _submit_async(api, "ag02-native-job")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(permit_entered.wait, 2)
            fence = core.jobs.row(native)["fence"]
            queued = await _submit_async(api, "ag02-other-job")
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                cancel = asyncio.create_task(api.post(f"/v1/jobs/{queued}/cancel", headers=OPERATOR))
                try:
                    assert await asyncio.to_thread(cancel_inside.wait, 2)
                    permit_resume.set()
                    assert await asyncio.to_thread(grant_entered.wait, 2)
                    assert (store.native_dir / fence / ".permitted").is_file()
                    still_blocked = not await asyncio.to_thread(grant_left.wait, 0.2)
                    assert still_blocked and not cancel.done() and not marker.exists()
                finally:
                    writer.rollback()
            response = await asyncio.wait_for(cancel, 5)
            assert response.status_code == 200 and response.json()["state"] == "CANCELLED"
            await _wait_until(marker.exists)
            print("queued job's cancel waited on SQLite and held the unrelated native grant")
        finally:
            permit_resume.set()
            await api.post(f"/v1/jobs/{native}/cancel", headers=OPERATOR)
            await core.dispatcher.tick()
        final = await _wait_terminal_async(api, native)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []


async def test_ag03_store_usage_walk_can_still_stall_event_loop(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    original_usage = store.usage
    original_stop_requested = store._native_stop_requested
    entered, resume = threading.Event(), threading.Event()
    delay = loop.create_future()
    armed = True
    timer = None
    first_fence, second_fence = "ag03-scan", "ag03-other-fence"

    def hold_usage():
        nonlocal armed
        if armed:
            armed = False
            assert threading.get_ident() != loop_thread
            entered.set()
            assert resume.wait(5)
        return original_usage()

    def sample_lag(fence):
        nonlocal timer
        if fence == second_fence and threading.get_ident() == loop_thread and timer is None:
            start = time.monotonic()
            loop.call_soon(lambda: delay.set_result(time.monotonic() - start))
            timer = threading.Timer(0.35, resume.set)
            timer.start()
        return original_stop_requested(fence)

    async with app.router.lifespan_context(app):
        first = store.new_staging(first_fence)
        second = store.new_staging(second_fence)
        monkeypatch.setattr(store, "usage", hold_usage)
        monkeypatch.setattr(store, "_native_stop_requested", sample_lag)
        command = [sys.executable, "-I", "-c", "pass"]
        launch = asyncio.create_task(spawn_worker(first, command))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            other = await asyncio.wait_for(spawn_worker(second, command), 5)
            worker = await asyncio.wait_for(launch, 5)
            assert await worker.wait() == 0 and await other.wait() == 0
            lag = await asyncio.wait_for(delay, 1)
            assert lag >= 0.30
            print(f"second fence's synchronous ledger-lock wait delayed a ready callback {lag:.3f}s")
        finally:
            resume.set()
            if timer is not None:
                timer.cancel()
