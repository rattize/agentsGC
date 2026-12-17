"""Regressions for AG01-AG03 launch ownership, cancellation order and ledger waits.

Every test uses a disposable store, the loopback ASGI client and the standard
fake/mock runtime.  Native children are isolated processes supervised by the
real native supervisor; no GPU, model weight, credential or external service is
used.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import sqlite3
import sys
import threading
import time

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress, RuntimeFault
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import (
    PNG_79,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png, _wait_until
from tests.integration.test_recheck13_regressions import _install_fsync_gate
from tests.integration.test_recheck14_regressions import (
    CHILD_MARKER,
    _install_grant_observer,
)
from tests.integration.test_recheck15_regressions import _install_tree_scan_gate


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# ---------------------------------------------------------------------------
# AG01 — duplicate launch rejection keeps the winning stop intent
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stage", ["reservation", "permit"])
async def test_ag01_duplicate_during_launch_preserves_cancel_and_cleans(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    first_marker = tmp_path / f"ag01-{stage}-first.started"
    duplicate_marker = tmp_path / f"ag01-{stage}-duplicate.started"

    if stage == "reservation":
        hold, entered, release, _ = _install_tree_scan_gate(store)
        monkeypatch.setattr(store, "_tree_bytes", hold)
    else:
        hold, entered, release, _ = _install_fsync_gate(store)
        monkeypatch.setattr(os, "fsync", hold)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(first_marker)],
        )
        await worker.wait()
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, f"ag01-duplicate-{stage}")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
            assert grants == []
            with pytest.raises(RuntimeFault) as fault:
                await asyncio.wait_for(
                    spawn_worker(
                        store.staging_path(fence),
                        [sys.executable, "-I", "-c", CHILD_MARKER, str(duplicate_marker)],
                    ),
                    5,
                )
            assert fault.value.code == "INTERNAL"
            # The rejected duplicate must not erase the persisted stop.
            assert store._native_stop_requested(fence)
            assert grants == [] and not first_marker.exists()
            assert not duplicate_marker.exists()
        finally:
            release.set()
        await core.dispatcher.tick()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not first_marker.exists()
        assert not duplicate_marker.exists()
        assert not store._native_stop_requested(fence)
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        assert not store._native_order_locks


async def test_ag01_duplicate_after_child_started_preserves_cleanup_and_handoff(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ag01-running.pid"
    duplicate_marker = tmp_path / "ag01-running-duplicate.started"
    ordinary_run = core.adapters["mock"].run

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        await asyncio.Future()

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ag01-duplicate-running")
        await core.dispatcher.tick()
        await _wait_until(marker.exists, 5)
        assert grants == [b"L"]
        pid = int(marker.read_text())
        fence = core.jobs.row(job)["fence"]
        assert fence is not None and store.native_active_for(fence)

        response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
        assert response.status_code == 200
        assert response.json()["state"] == "CANCELLING"
        assert store._native_stop_requested(fence)
        with pytest.raises(RuntimeFault) as fault:
            await asyncio.wait_for(
                spawn_worker(
                    store.staging_path(fence),
                    [sys.executable, "-I", "-c", CHILD_MARKER, str(duplicate_marker)],
                ),
                5,
            )
        assert fault.value.code == "INTERNAL"
        assert store._native_stop_requested(fence)
        assert grants == [b"L"] and not duplicate_marker.exists()

        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        await _wait_until(lambda: _pid_gone(pid), 5)
        assert not duplicate_marker.exists()
        assert grants == [b"L"]
        assert not store._native_stop_requested(fence)
        assert not store.native_active
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]

        # Handoff: the same slots are usable after the rejected duplicate and
        # terminal cleanup, with no stale stop intent blocking a new fence.
        monkeypatch.setattr(core.adapters["mock"], "run", ordinary_run)
        following = await _submit_async(api, "ag01-after-handoff")
        await core.dispatcher.tick()
        result = await _wait_terminal_async(api, following)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert result["state"] == "SUCCEEDED" and result["artifact_ids"]
        assert store.reserved_bytes == 0
        assert store.capacity_used() == store.usage() > len(PNG_79)
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_ag01_cleanup_retry_releases_stop_intent_after_unverified_failure(
    tmp_path, monkeypatch
):
    from tests.integration.test_recheck14_regressions import _install_stop_observer

    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    stopping = asyncio.Event()
    _install_stop_observer(monkeypatch, store, stopping)
    hold, entered, release, _ = _install_fsync_gate(store)
    monkeypatch.setattr(os, "fsync", hold)
    marker = tmp_path / "ag01-unverified.started"
    real_force = storage._force_rmtree
    fail_cleanup = {"value": False}

    def cleanup(path):
        if (
            fail_cleanup["value"]
            and path.parent == store.native_dir
            and path.name.startswith(storage.RETIRED_NATIVE_PREFIX)
        ):
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return real_force(path)

    monkeypatch.setattr(storage, "_force_rmtree", cleanup)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ag01-unverified-cleanup")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
            await core.dispatcher.tick()
            await asyncio.wait_for(stopping.wait(), 2)
            assert not grants and not marker.exists()
            fail_cleanup["value"] = True
        finally:
            release.set()
        final = await _wait_terminal_async(api, job, timeout=10)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert final["artifact_ids"] == [] and grants == []
        assert not marker.exists()
        assert store.native_active and store.reserved_bytes > 0
        assert store._native_stop_requested(fence)

        fail_cleanup["value"] = False
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert not core.store_io.pending_cleanup
        assert not store._native_stop_requested(fence)
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


# ---------------------------------------------------------------------------
# AG02 — per-fence cancellation ordering and SQLite writer independence
# ---------------------------------------------------------------------------
async def test_ag02_queued_cancel_sqlite_wait_does_not_block_other_grant(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ag02-other-fence.started"
    hold, permit_entered, permit_release, _ = _install_fsync_gate(store)
    monkeypatch.setattr(os, "fsync", hold)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        await worker.wait()
        raise AssertionError("the adapter should be cancelled")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        native = await _submit_async(api, "ag02-native-grant")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(permit_entered.wait, 5)
            fence = core.jobs.row(native)["fence"]
            assert fence is not None and not grants
            queued = await _submit_async(api, "ag02-queued-cancel")
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                cancel = asyncio.create_task(
                    api.post(f"/v1/jobs/{queued}/cancel", headers=OPERATOR)
                )
                try:
                    await asyncio.sleep(0.05)
                    assert not cancel.done()
                    # A QUEUED cancel must not take any fence ordering lock
                    # while waiting for the SQLite writer.
                    assert store._native_order_locks == {}
                    permit_release.set()
                    await _wait_until(marker.exists, 5)
                    assert not cancel.done()
                    assert grants == [b"L"]
                    assert store.native_active_for(fence)
                finally:
                    writer.rollback()
            response = await asyncio.wait_for(cancel, 5)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLED"
            pid = int(marker.read_text())
        finally:
            permit_release.set()
        cancelled = await api.post(f"/v1/jobs/{native}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "CANCELLING"
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, native)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        await _wait_until(lambda: _pid_gone(pid), 5)
        assert not store.native_active
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0
        assert not store._native_order_locks
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_ag02_same_fence_cancel_lock_spans_sqlite_wait_and_blocks_grant(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ag02-same-fence.started"
    hold, permit_entered, permit_release, _ = _install_fsync_gate(store)
    monkeypatch.setattr(os, "fsync", hold)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        await worker.wait()
        raise AssertionError("the cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ag02-same-fence-order")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(permit_entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            assert fence is not None and not grants
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                cancel = asyncio.create_task(
                    api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
                )
                try:
                    await _wait_until(lambda: fence in store._native_order_locks, 2)
                    assert not cancel.done()
                    # The same-fence cancel acquired its ordering lock before
                    # waiting on SQLite, so a grant for that fence must wait.
                    permit_release.set()
                    await asyncio.sleep(0.15)
                    assert grants == [] and not marker.exists(), cancel
                    assert store._native_order_locks
                finally:
                    writer.rollback()
            response = await asyncio.wait_for(cancel, 5)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
        finally:
            permit_release.set()
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not store._native_stop_requested(fence)
        assert not store.native_active
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0
        assert not store._native_order_locks
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_ag02_db_busy_cancel_retry_releases_fence_lock_and_queued_jobs(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    _short_busy_timeout(core)
    store = core.objects
    principal = core.settings.principal("operator")
    async with app.router.lifespan_context(app), _client(app) as api:
        queued = await _submit_async(api, "ag02-busy-queued")
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                with pytest.raises(sqlite3.OperationalError):
                    core.jobs.request_cancel(principal, queued)
                assert not store._native_order_locks
            finally:
                writer.rollback()
        result = await asyncio.to_thread(core.jobs.request_cancel, principal, queued)
        assert result["state"] == "CANCELLED"
        assert not store._native_order_locks

        # A running job's fence lock is also released on DB_BUSY and can be
        # acquired on the successful retry without waiting for SQLite first.
        marker = tmp_path / "ag02-busy-running.started"
        grants = _install_grant_observer(monkeypatch)
        hold, permit_entered, permit_release, _ = _install_fsync_gate(store)
        monkeypatch.setattr(os, "fsync", hold)

        async def run(plan, emit):
            await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
            worker = await spawn_worker(
                plan.staging,
                [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
            )
            await worker.wait()
            raise AssertionError("the cancelled adapter should not continue")

        monkeypatch.setattr(core.adapters["mock"], "run", run)
        running = await _submit_async(api, "ag02-busy-running")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(permit_entered.wait, 5)
            fence = core.jobs.row(running)["fence"]
            assert fence is not None and not grants
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    with pytest.raises(sqlite3.OperationalError):
                        core.jobs.request_cancel(principal, running)
                    assert fence not in store._native_order_locks
                finally:
                    writer.rollback()
            response = await api.post(f"/v1/jobs/{running}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
        finally:
            permit_release.set()
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, running)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not store._native_order_locks
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0


# ---------------------------------------------------------------------------
# AG03 — ledger scans stay off the event loop and reservation waits are async
# ---------------------------------------------------------------------------
async def test_ag03_usage_walk_keeps_rest_get_and_other_cpu_slot_progress(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    ordinary_run = core.adapters["mock"].run
    first = {"enabled": True}
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    real_usage = store.usage
    entered, release = threading.Event(), threading.Event()
    armed = {"value": True}
    threads: list[int] = []

    def hold_usage():
        if armed["value"]:
            armed["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(10)
        return real_usage()

    async def run(plan, emit):
        if first["enabled"]:
            first["enabled"] = False
            worker = await spawn_worker(
                plan.staging, [sys.executable, "-I", "-c", "pass"]
            )
            assert await worker.wait() == 0
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        existing = await _upload_png(api, "ag03-existing")
        assert existing.status_code == 201, existing.text
        existing_id = existing.json()["id"]
        monkeypatch.setattr(store, "usage", hold_usage)
        blocked = await _submit_async(api, "ag03-usage-blocked")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != loop_thread
            fence = core.jobs.row(blocked)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)

            content = await asyncio.wait_for(
                api.get(f"/v1/assets/{existing_id}/content", headers=OPERATOR), 2
            )
            assert content.status_code == 200 and content.content == PNG_79
            other = await _submit_async(api, "ag03-other-cpu-slot")
            await core.dispatcher.tick()
            other_final = await _wait_terminal_async(api, other, timeout=5)
            assert other_final["state"] == "SUCCEEDED" and other_final["artifact_ids"]
            assert not release.is_set()
            current = await api.get(f"/v1/jobs/{blocked}", headers=OPERATOR)
            assert current.json()["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            )
            # A ready callback still runs while the scan is held.
            lag = await asyncio.wait_for(_callback_lag(loop), 2)
            assert lag < 0.2
            assert threads[0] != loop_thread
        finally:
            release.set()
        final = await _wait_terminal_async(api, blocked)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
        assert not core.store_io.pending_cleanup
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())


async def _callback_lag(loop: asyncio.AbstractEventLoop) -> float:
    future: asyncio.Future[float] = loop.create_future()
    started = time.monotonic()
    loop.call_soon(lambda: future.set_result(time.monotonic() - started))
    return await future


async def test_ag03_reservation_lock_wait_can_cancel_without_stalling_loop(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    loop = asyncio.get_running_loop()
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ag03-cancel-child.started"

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("the cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lock_entered, lock_release = threading.Event(), threading.Event()

    def hold_ledger_lock():
        with store._lock:
            lock_entered.set()
            assert lock_release.wait(10)

    holder = threading.Thread(target=hold_ledger_lock, daemon=True)
    async with app.router.lifespan_context(app), _client(app) as api:
        holder.start()
        assert await asyncio.to_thread(lock_entered.wait, 2)
        try:
            job = await _submit_async(api, "ag03-ledger-wait-cancel")
            await core.dispatcher.tick()
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            await _wait_until(
                lambda: fence in store._native_launches
                and core.store_io.has_inflight(fence),
                5,
            )
            assert not grants and not marker.exists()
            lag = await asyncio.wait_for(_callback_lag(loop), 2)
            assert lag < 0.2
            current = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
            assert current.status_code == 200
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
            assert not grants and not marker.exists()
            await core.dispatcher.tick()
            # The cancellation handler waits on the worker's real ledger wait
            # without blocking the event loop or spawning the child.
            assert await asyncio.wait_for(_callback_lag(loop), 2) < 0.2
        finally:
            lock_release.set()
            holder.join(timeout=5)
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not store._native_stop_requested(fence)
        assert not store.native_active
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        assert not store._native_order_locks


async def test_ag03_ledger_wait_shutdown_keeps_lock_until_worker_finishes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ag03-shutdown-child.started"

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("the shutdown adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lock_entered, lock_release = threading.Event(), threading.Event()

    def hold_ledger_lock():
        with store._lock:
            lock_entered.set()
            assert lock_release.wait(10)

    holder = threading.Thread(target=hold_ledger_lock, daemon=True)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            holder.start()
            assert await asyncio.to_thread(lock_entered.wait, 2)
            try:
                job = await _submit_async(api, "ag03-ledger-wait-shutdown")
                await core.dispatcher.tick()
                fence = core.jobs.row(job)["fence"]
                assert fence is not None
                await _wait_until(
                    lambda: fence in store._native_launches
                    and core.store_io.has_inflight(fence),
                    5,
                )
                assert not grants and not marker.exists()
                exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await asyncio.sleep(0.15)
                assert not exiting.done()
                assert core._store_lock is not None
                with pytest.raises(StoreLocked):
                    Container(core.settings).acquire_store()
                assert not grants and not marker.exists()
            finally:
                lock_release.set()
                holder.join(timeout=5)
            await asyncio.wait_for(exiting, 10)
            exiting = None
            assert core._store_lock is None
    finally:
        lock_release.set()
        holder.join(timeout=5)
        if exiting is not None:
            await asyncio.gather(exiting, return_exceptions=True)
        if core._store_lock is not None:
            await lifespan.__aexit__(None, None, None)

    assert grants == [] and not marker.exists()
    assert not store.native_active and store.reserved_bytes == 0
    assert not list(store.native_dir.iterdir())
    assert not list(store.staging_dir.iterdir())

    successor = _build_app(tmp_path)
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        document = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
        assert document.status_code == 200
        body = document.json()
        assert body["state"] == "INTERRUPTED"
        assert body["error"]["code"] == "RESTARTED"
        assert body["artifact_ids"] == []
        following = await _submit_async(api, "ag03-after-shutdown")
        await successor.state.container.dispatcher.tick()
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
