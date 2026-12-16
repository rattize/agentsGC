"""Regressions for the AF01-AF02 native cancellation and reservation fixes."""

from __future__ import annotations

import asyncio
import errno
import os
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress
from studio.core.config import LimitsSettings
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from tests.integration.support import OPERATOR, base_config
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


def _install_tree_scan_gate(store, *, hold_seconds: float = 10.0):
    real_walk = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    enabled = {"value": True}
    threads: list[int] = []

    def hold_walk(path):
        if enabled["value"] and path.parent == store.staging_dir:
            enabled["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(hold_seconds)
        return real_walk(path)

    return hold_walk, entered, release, threads


async def test_af01_rest_cancel_with_delayed_dispatcher_stops_grant_and_child(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    core.dispatcher.tick_seconds = 0.02
    marker = tmp_path / "af01-child.started"
    hold_sync, entered_sync, release_sync, _ = _install_fsync_gate(store)
    grants = _install_grant_observer(monkeypatch)
    before_poll, release_poll = asyncio.Event(), asyncio.Event()
    pause_poll = {"value": False}
    original_expiry = core.dispatcher._expire_wait_deadlines

    async def hold_poll():
        if pause_poll["value"]:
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
    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "fsync", hold_sync)
        job = await _submit_async(api, "af01-cancel-commit-before-grant")
        try:
            assert await asyncio.to_thread(entered_sync.wait, 5)
            pause_poll["value"] = True
            await asyncio.wait_for(before_poll.wait(), 5)
            cancelled = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert cancelled.status_code == 200
            assert cancelled.json()["state"] == "CANCELLING"
            assert grants == [] and not marker.exists()
            release_sync.set()
            await _wait_until(
                lambda: not store.native_active
                and store.reserved_bytes == 0
                and not list(store.native_dir.iterdir()),
                timeout=5,
            )
            await asyncio.sleep(0.05)
            assert grants == [] and not marker.exists()
        finally:
            release_sync.set()
            release_poll.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_af01_grant_first_control_then_cancel_reaps_child(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "af01-granted.pid"
    grants = _install_grant_observer(monkeypatch)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)]
        )
        await asyncio.Future()

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "af01-grant-first")
        await core.dispatcher.tick()
        await _wait_until(marker.exists, 5)
        assert len(grants) == 1
        pid = int(marker.read_text())
        os.kill(pid, 0)
        cancel = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
        assert cancel.status_code in (200, 202)
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert len(grants) == 1
        await _wait_until(lambda: _pid_gone(pid), 5)
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def test_af01_cancel_during_reservation_scan_releases_reservation(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "af01-reservation-child.started"
    grants = _install_grant_observer(monkeypatch)
    hold_walk, entered, release, threads = _install_tree_scan_gate(store)
    monkeypatch.setattr(store, "_tree_bytes", hold_walk)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)]
        )
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "af01-cancel-during-reservation")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != threading.get_ident()
            fence = core.jobs.row(job)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)
            assert grants == [] and not marker.exists()
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code in (200, 202)
            assert response.json()["state"] == "CANCELLING"
            assert grants == [] and not marker.exists()
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_af02_reservation_scan_off_loop_keeps_get_and_other_slot_progress(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    ordinary_run = core.adapters["mock"].run
    first_run = {"enabled": True}
    hold_walk, entered, release, threads = _install_tree_scan_gate(store)
    monkeypatch.setattr(store, "_tree_bytes", hold_walk)

    async def run(plan, emit):
        if first_run["enabled"]:
            first_run["enabled"] = False
            worker = await spawn_worker(
                plan.staging, [sys.executable, "-I", "-c", "pass"]
            )
            assert await worker.wait() == 0
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        existing = await _upload_png(api, "af02-existing")
        assert existing.status_code == 201
        existing_id = existing.json()["id"]
        blocked = await _submit_async(api, "af02-scan-blocked")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != threading.get_ident()
            fence = core.jobs.row(blocked)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)
            content = await asyncio.wait_for(
                api.get(f"/v1/assets/{existing_id}/content", headers=OPERATOR), 2
            )
            assert content.status_code == 200 and content.content == PNG_79
            other = await _submit_async(api, "af02-other-slot")
            await core.dispatcher.tick()
            other_final = await _wait_terminal_async(api, other, timeout=5)
            assert other_final["state"] == "SUCCEEDED" and other_final["artifact_ids"]
            current = await api.get(f"/v1/jobs/{blocked}", headers=OPERATOR)
            assert current.json()["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            )
            assert core.store_io.has_inflight(fence)
        finally:
            release.set()
        final = await _wait_terminal_async(api, blocked)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
        assert not core.store_io.pending_cleanup
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())


async def test_af02_shutdown_during_reservation_scan_keeps_flock_and_cleans(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    marker = tmp_path / "af02-shutdown-child.started"
    grants = _install_grant_observer(monkeypatch)
    hold_walk, entered, release, threads = _install_tree_scan_gate(store)
    monkeypatch.setattr(store, "_tree_bytes", hold_walk)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)]
        )
        raise AssertionError("shutdown adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            job = await _submit_async(api, "af02-shutdown-reservation")
            await core.dispatcher.tick()
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != threading.get_ident()
            fence = core.jobs.row(job)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)
            assert grants == [] and not marker.exists()
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.15)
            assert not exiting.done()
            assert core._store_lock is not None
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
            assert grants == [] and not marker.exists()
            release.set()
            await asyncio.wait_for(exiting, 10)
            exiting = None
        assert core._store_lock is None
    finally:
        release.set()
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
        following = await _submit_async(api, "af02-after-shutdown")
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]

async def test_af02_multiple_reservations_and_capacity_limit_are_atomic(
    tmp_path, monkeypatch
):
    store = storage.ObjectStore(
        tmp_path,
        LimitsSettings(
            store_bytes=1001,
            reserve_bytes=1,
            max_artifacts=4,
            max_job_bytes=600,
        ),
    )
    store.ensure_layout()
    staging_one = store.new_staging("af02-reserve-one")
    staging_two = store.new_staging("af02-reserve-two")
    staging_three = store.new_staging("af02-reserve-three")
    real_walk = store._tree_bytes
    lock = threading.Lock()
    both_scans = threading.Event()
    release = threading.Event()
    scans = {"count": 0}

    def concurrent_walk(path):
        if path.parent == store.staging_dir:
            with lock:
                scans["count"] += 1
                if scans["count"] == 2:
                    both_scans.set()
            assert release.wait(5)
        return real_walk(path)

    monkeypatch.setattr(store, "_tree_bytes", concurrent_walk)
    first = asyncio.create_task(
        asyncio.to_thread(store._open_native, "af02-reserve-one", staging_one)
    )
    second = asyncio.create_task(
        asyncio.to_thread(store._open_native, "af02-reserve-two", staging_two)
    )
    try:
        assert await asyncio.to_thread(both_scans.wait, 2)
        assert scans["count"] == 2
    finally:
        release.set()
    try:
        reservation_one, quota_one, _ = await asyncio.wait_for(first, 5)
        reservation_two, quota_two, _ = await asyncio.wait_for(second, 5)
        assert {quota_one, quota_two} == {600, 400}
        assert store.reserved_bytes == 1000
        assert store.native_active
        with pytest.raises(storage.StorageError) as fault:
            store._open_native("af02-reserve-three", staging_three)
        assert fault.value.code == "DISK_FULL"
        assert store.reserved_bytes == 1000
    finally:
        if "reservation_one" in locals():
            store._close_native("af02-reserve-one", staging_one, reservation_one)
        if "reservation_two" in locals():
            store._close_native("af02-reserve-two", staging_two, reservation_two)
    assert not store.native_active and store.reserved_bytes == 0
    assert store.capacity_used() == 0
