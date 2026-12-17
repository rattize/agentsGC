"""Regressions for AH01 staging/native capacity accounting and AH02 monitor I/O.

All stores are disposable, native children run in isolated processes behind the
real supervisor, and the tests use only the loopback ASGI client and the
standard mock/fake runtime.  No GPU, weight, credential or external service is
used.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from studio.backends.paths import spawn_worker, write_artifact
from studio.contracts.runtime import Progress, RuntimeFault
from studio.core.config import LimitsSettings
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from studio.storage.objects import ObjectStore
from tests.integration.support import OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    PNG_79,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png, _wait_until
from tests.integration.test_recheck14_regressions import (
    CHILD_MARKER,
    _install_grant_observer,
)
from tests.integration.test_recheck15_regressions import _install_tree_scan_gate


CHILD_SLEEP_MARKER = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(float(sys.argv[2]))
"""

DIRECT_WRITE_BYPASS = """
import os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
marker = Path(sys.argv[2])
marker.write_text(str(os.getpid()))
os.chmod(root, 0o700)
(root / "raw.bin").write_bytes(b"x" * 20)
time.sleep(30)
"""


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _limits(*, store_bytes: int, max_job_bytes: int = 100) -> LimitsSettings:
    return LimitsSettings(
        store_bytes=store_bytes,
        reserve_bytes=1,
        max_job_bytes=max_job_bytes,
        max_artifacts=4,
    )


# ---------------------------------------------------------------------------
# AH01 — same-fence write/native switch accounting and ordering
# ---------------------------------------------------------------------------
async def test_ah01_write_after_baseline_is_charged_and_next_write_rejected(
    tmp_path, monkeypatch
):
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100}
        ),
    )
    store = app.state.container.objects
    real_tree = store._tree_bytes
    real_begin = store._begin_native_output
    baseline_read, finish_baseline = threading.Event(), threading.Event()
    quota_reserved, finish_lease = threading.Event(), threading.Event()
    grants = _install_grant_observer(monkeypatch)
    first_fence, second_fence = "ah01-first", "ah01-second"
    first = store.staging_path(first_fence)

    def hold_after_baseline(path):
        total = real_tree(path)
        if path == first and not baseline_read.is_set():
            baseline_read.set()
            assert finish_baseline.wait(5)
        return total

    def hold_before_lease(fence, root):
        if fence == first_fence:
            quota_reserved.set()
            assert finish_lease.wait(5)
        return real_begin(fence, root)

    async with app.router.lifespan_context(app):
        store.new_staging(first_fence)
        second = store.new_staging(second_fence)
        monkeypatch.setattr(store, "_tree_bytes", hold_after_baseline)
        monkeypatch.setattr(store, "_begin_native_output", hold_before_lease)
        launch = asyncio.create_task(
            spawn_worker(first, [sys.executable, "-I", "-c", "pass"])
        )
        stop = None
        try:
            assert await asyncio.to_thread(baseline_read.wait, 2)
            await asyncio.to_thread(write_artifact, first, "prepared.bin", b"x" * 40)
            assert store.capacity_used() == 40
            finish_baseline.set()
            assert await asyncio.to_thread(quota_reserved.wait, 2)
            # 40 B existing + 60 B output quota: all excluded bytes are moved
            # into the ledger reservation, so the 100 B budget is fully used.
            assert store.reserved_bytes == 100
            assert store.capacity_used() == 100
            with pytest.raises(RuntimeFault) as fault:
                await asyncio.to_thread(
                    write_artifact, second, "another.bin", b"y" * 40
                )
            assert fault.value.code == "DISK_FULL"
            assert not (second / "another.bin").exists()
            assert store.capacity_used() == 100
            assert grants == []
            stop = asyncio.create_task(store.stop_native_async(first_fence))
            await _wait_until(lambda: store._native_stop_requested(first_fence), 2)
        finally:
            finish_baseline.set()
            finish_lease.set()
        with pytest.raises(RuntimeFault) as launch_fault:
            await asyncio.wait_for(launch, 5)
        assert launch_fault.value.code == "INTERNAL"
        assert stop is not None
        await asyncio.wait_for(stop, 5)
        assert grants == []
        await asyncio.to_thread(store.cleanup_staging, first_fence)
        assert store.capacity_used() == 0
        # Capacity recovered after cleanup is usable by the next writer.
        await asyncio.to_thread(write_artifact, second, "another.bin", b"y" * 40)
        assert store.capacity_used() == 40
        await asyncio.to_thread(store.cleanup_staging, second_fence)
        assert store.capacity_used() == 0
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())


async def test_ah01_in_progress_same_fence_write_orders_before_native_switch(
    tmp_path, monkeypatch
):
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100}
        ),
    )
    store = app.state.container.objects
    fence = "ah01-in-progress"
    real_settle = store._settle_rename
    commit_entered, release_commit = threading.Event(), threading.Event()

    async with app.router.lifespan_context(app):
        staging = store.new_staging(fence)
        target = staging / "prepared.bin"

        def hold_commit(reservation, size, temp, destination):
            if Path(destination) == target and not commit_entered.is_set():
                commit_entered.set()
                assert release_commit.wait(5)
            return real_settle(reservation, size, temp, destination)

        monkeypatch.setattr(store, "_settle_rename", hold_commit)
        writer = asyncio.create_task(
            asyncio.to_thread(write_artifact, staging, "prepared.bin", b"x" * 40)
        )
        try:
            assert await asyncio.to_thread(commit_entered.wait, 2)
            launch = asyncio.create_task(
                spawn_worker(staging, [sys.executable, "-I", "-c", "pass"])
            )
            await asyncio.sleep(0.05)
            # The native switch waits for the in-progress write to settle and
            # must not exclude the tree while its temp rename is unfinished.
            assert not store._native_reservations
            assert not launch.done()
            release_commit.set()
            await asyncio.wait_for(writer, 5)
            worker = await asyncio.wait_for(launch, 5)
            assert worker._baseline == 40
            assert store.reserved_bytes == 100
            assert store.capacity_used() == 100
            assert await asyncio.wait_for(worker.wait(), 5) == 0
            assert store.usage() == 40
            assert store.reserved_bytes == 0
            assert store.capacity_used() == 40
        finally:
            release_commit.set()
        await asyncio.to_thread(store.cleanup_staging, fence)
        assert store.capacity_used() == 0
        assert not store._native_reservations
        assert not store._native_order_locks


async def test_ah01_concurrent_reservations_retry_on_ledger_generation_change(
    tmp_path, monkeypatch
):
    store = ObjectStore(tmp_path, _limits(store_bytes=201, max_job_bytes=120))
    store.ensure_layout()
    first = store.new_staging("ah01-gen-first")
    second = store.new_staging("ah01-gen-second")
    third = store.new_staging("ah01-gen-third")
    real_free = storage.free_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": True}

    def hold_free(root):
        result = real_free(root)
        if armed["value"]:
            armed["value"] = False
            entered.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(storage, "free_bytes", hold_free)
    first_open = asyncio.create_task(
        asyncio.to_thread(store._open_native, "ah01-gen-first", first)
    )
    second_open = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        second_open = asyncio.create_task(
            asyncio.to_thread(store._open_native, "ah01-gen-second", second)
        )
        reservation_two, quota_two, baseline_two = await asyncio.wait_for(
            second_open, 5
        )
        assert baseline_two == 0 and quota_two == 120
        assert store.reserved_bytes == 120
        release.set()
        reservation_one, quota_one, baseline_one = await asyncio.wait_for(
            first_open, 5
        )
        assert baseline_one == 0 and quota_one == 80
        assert (reservation_one.amount, reservation_two.amount) == (80, 120)
        assert store.reserved_bytes == 200
        assert store.capacity_used() == 200
        with pytest.raises(storage.StorageError) as fault:
            store._open_native("ah01-gen-third", third)
        assert fault.value.code == "DISK_FULL"
        assert store.reserved_bytes == 200
        store._close_native("ah01-gen-first", first, reservation_one)
        store._close_native("ah01-gen-second", second, reservation_two)
    finally:
        release.set()
        if not first_open.done():
            await asyncio.gather(first_open, return_exceptions=True)
        if second_open is not None and not second_open.done():
            await asyncio.gather(second_open, return_exceptions=True)
    assert store.capacity_used() == 0
    assert not store.native_active


async def test_ah01_rest_cancel_after_baseline_write_suppresses_grant_and_cleans(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100}
        ),
    )
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ah01-cancel-child.started"
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()

    def hold_first_baseline(path):
        total = real_tree(path)
        if path.parent == store.staging_dir and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return total

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(store, "_tree_bytes", hold_first_baseline)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ah01-cancel-after-baseline")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            staging = store.staging_path(fence)
            await asyncio.to_thread(write_artifact, staging, "prepared.bin", b"x" * 40)
            assert store.capacity_used() == 40
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            assert store._native_stop_requested(fence)
            assert grants == [] and not marker.exists()
        finally:
            release.set()
        await core.dispatcher.tick()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        assert grants == [] and not marker.exists()
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        assert not store._native_order_locks


async def test_ah01_shutdown_after_baseline_write_keeps_flock_and_cleans(
    tmp_path, monkeypatch
):
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100}
        ),
    )
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    core.dispatcher.tick_seconds = 60
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ah01-shutdown-child.started"
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()

    def hold_first_baseline(path):
        total = real_tree(path)
        if path.parent == store.staging_dir and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return total

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("shutdown adapter should not continue")

    monkeypatch.setattr(store, "_tree_bytes", hold_first_baseline)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            job = await _submit_async(api, "ah01-shutdown-after-baseline")
            await core.dispatcher.tick()
            assert await asyncio.to_thread(entered.wait, 5)
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            staging = store.staging_path(fence)
            await asyncio.to_thread(write_artifact, staging, "prepared.bin", b"x" * 40)
            assert store.capacity_used() == 40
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
    assert store.capacity_used() == 0

    successor = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100}
        ),
    )
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        document = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
        assert document.status_code == 200
        body = document.json()
        assert body["state"] == "INTERRUPTED"
        assert body["error"]["code"] == "RESTARTED"
        assert body["artifact_ids"] == []


# ---------------------------------------------------------------------------
# AH02 — off-loop tracked monitor scan, shutdown and stale-result checks
# ---------------------------------------------------------------------------
async def test_ah02_monitor_scan_keeps_get_and_other_cpu_slot_progress(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    ordinary_run = core.adapters["mock"].run
    child_marker = tmp_path / "ah02-running.pid"
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}
    threads: list[int] = []

    def hold_live_scan(path):
        if armed["value"] and child_marker.exists():
            armed["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(10)
        return real_tree(path)

    first = {"enabled": True}

    async def run(plan, emit):
        if first["enabled"]:
            first["enabled"] = False
            worker = await spawn_worker(
                plan.staging,
                [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(child_marker), "1.5"],
            )
            assert await worker.wait() == 0
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(store, "_tree_bytes", hold_live_scan)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        existing = await _upload_png(api, "ah02-existing")
        assert existing.status_code == 201, existing.text
        existing_id = existing.json()["id"]
        blocked = await _submit_async(api, "ah02-monitor-blocked")
        await core.dispatcher.tick()
        try:
            await _wait_until(child_marker.exists, 5)
            fence = core.jobs.row(blocked)["fence"]
            assert fence is not None
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != loop_thread
            assert core.store_io.has_inflight(fence)

            content = await asyncio.wait_for(
                api.get(f"/v1/assets/{existing_id}/content", headers=OPERATOR), 2
            )
            assert content.status_code == 200 and content.content == PNG_79
            other = await _submit_async(api, "ah02-other-cpu")
            await core.dispatcher.tick()
            other_final = await _wait_terminal_async(api, other, timeout=5)
            assert other_final["state"] == "SUCCEEDED" and other_final["artifact_ids"]
            lag = await _callback_lag(loop)
            assert lag < 0.2
            assert not release.is_set()
            current = await api.get(f"/v1/jobs/{blocked}", headers=OPERATOR)
            assert current.json()["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            )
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


async def test_ah02_monitor_scan_shutdown_keeps_flock_until_io_finishes(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    marker = tmp_path / "ah02-shutdown.pid"
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}

    def hold_live_scan(path):
        if armed["value"] and marker.exists():
            armed["value"] = False
            entered.set()
            assert release.wait(10)
        return real_tree(path)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(marker), "30"],
        )
        await worker.wait()
        raise AssertionError("shutdown adapter should not continue")

    monkeypatch.setattr(store, "_tree_bytes", hold_live_scan)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            job = await _submit_async(api, "ah02-shutdown-monitor")
            await core.dispatcher.tick()
            await _wait_until(marker.exists, 5)
            pid = int(marker.read_text())
            fence = core.jobs.row(job)["fence"]
            assert fence is not None and store.native_active_for(fence)
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 5)
            assert core.store_io.has_inflight(fence)
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.15)
            assert not exiting.done()
            assert core._store_lock is not None
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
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

    await _wait_until(lambda: _pid_gone(pid), 5)
    assert grants == [b"L"]
    assert not store.native_active and store.reserved_bytes == 0
    assert not list(store.native_dir.iterdir())
    assert not list(store.staging_dir.iterdir())
    assert not core.store_io.pending_cleanup

    successor = _build_app(tmp_path)
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        body = (await api.get(f"/v1/jobs/{job}", headers=OPERATOR)).json()
        assert body["state"] == "INTERRUPTED"
        assert body["error"]["code"] == "RESTARTED"
        assert body["artifact_ids"] == []
        following = await _submit_async(api, "ah02-after-shutdown")
        await successor.state.container.dispatcher.tick()
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]


async def test_ah02_monitor_cancel_during_scan_cleans_without_grant_leak(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    marker = tmp_path / "ah02-cancel.pid"
    grants = _install_grant_observer(monkeypatch)
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}

    def hold_live_scan(path):
        if armed["value"] and marker.exists():
            armed["value"] = False
            entered.set()
            assert release.wait(10)
        return real_tree(path)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(marker), "30"],
        )
        await worker.wait()
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(store, "_tree_bytes", hold_live_scan)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ah02-cancel-monitor")
        await core.dispatcher.tick()
        try:
            await _wait_until(marker.exists, 5)
            pid = int(marker.read_text())
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 5)
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code == 200
            assert response.json()["state"] == "CANCELLING"
            await core.dispatcher.tick()
            assert await asyncio.wait_for(_callback_lag(asyncio.get_running_loop()), 2) < 0.2
            assert store.native_active_for(fence)
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        assert final["state"] == "CANCELLED" and final["artifact_ids"] == []
        await _wait_until(lambda: _pid_gone(pid), 5)
        assert grants == [b"L"]
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert not core.store_io.pending_cleanup
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_ah02_deadline_during_monitor_scan_settles_timeout_and_cleans(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    marker = tmp_path / "ah02-deadline.pid"
    grants = _install_grant_observer(monkeypatch)
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}

    def hold_live_scan(path):
        if armed["value"] and marker.exists():
            armed["value"] = False
            entered.set()
            assert release.wait(10)
        return real_tree(path)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(marker), "30"],
        )
        await worker.wait()
        raise AssertionError("timed out adapter should not continue")

    monkeypatch.setattr(store, "_tree_bytes", hold_live_scan)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ah02-deadline-monitor")
        await core.dispatcher.tick()
        try:
            await _wait_until(marker.exists, 5)
            pid = int(marker.read_text())
            fence = core.jobs.row(job)["fence"]
            assert fence is not None
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 5)
            # Let the model execution deadline fire while the monitor walk is
            # still held; settlement must converge after the real I/O ends.
            await asyncio.sleep(1.2)
            assert store.native_active_for(fence)
        finally:
            release.set()
        await core.dispatcher.tick()
        final = await _wait_terminal_async(api, job, timeout=10)
        await asyncio.wait_for(core.dispatcher.drain(), 10)
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "TIMEOUT"
        assert final["artifact_ids"] == []
        await _wait_until(lambda: _pid_gone(pid), 5)
        assert grants == [b"L"]
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert not core.store_io.pending_cleanup
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


async def test_ah02_monitor_detects_direct_write_and_reaps_child(tmp_path):
    store = ObjectStore(tmp_path, _limits(store_bytes=101, max_job_bytes=100))
    store.ensure_layout()
    fence = "ah02-direct-write"
    staging = store.new_staging(fence)
    pidfile = tmp_path / "ah02-direct.pid"

    worker = await spawn_worker(
        staging,
        [
            sys.executable,
            "-I",
            "-c",
            DIRECT_WRITE_BYPASS,
            str(staging),
            str(pidfile),
        ],
    )
    await _wait_until(pidfile.exists, 5)
    pid = int(pidfile.read_text())
    with pytest.raises(RuntimeFault) as fault:
        await asyncio.wait_for(worker.wait(), 5)
    assert fault.value.code == "DISK_FULL"
    await _wait_until(lambda: _pid_gone(pid), 5)
    assert not store.native_active and store.reserved_bytes == 0
    assert store.capacity_used() == 0
    assert not list(store.native_dir.iterdir())
    assert not list(store.staging_dir.iterdir())


async def test_ah02_stale_monitor_result_does_not_affect_reused_fence(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    fence = "ah02-reused-fence"
    marker = tmp_path / "ah02-old.pid"
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}

    def hold_stale_scan(path):
        total = real_tree(path)
        if armed["value"] and path == store.staging_path(fence):
            armed["value"] = False
            entered.set()
            assert release.wait(5)
            return total + 1000
        return total

    async with app.router.lifespan_context(app):
        monkeypatch.setattr(store, "_tree_bytes", hold_stale_scan)
        try:
            old_staging = store.new_staging(fence)
            old = await spawn_worker(
                old_staging,
                [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(marker), "30"],
            )
            await _wait_until(marker.exists, 5)
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 5)
            # Synchronous cleanup must wait for the in-flight monitor walk and
            # invalidate its stale result before releasing the fence.
            cleanup = asyncio.create_task(
                asyncio.to_thread(store.cleanup_staging, fence)
            )
            await _wait_until(lambda: old._monitor_closed, 2)
            assert not cleanup.done()
            assert old_staging.exists() and store.reserved_bytes > 0
            release.set()
            await asyncio.wait_for(cleanup, 5)
            await asyncio.sleep(0.05)
            assert old._settled and not old._killed
            assert not old_staging.exists() and store.reserved_bytes == 0
            new_staging = store.new_staging(fence)
            replacement = await spawn_worker(
                new_staging, [sys.executable, "-I", "-c", "pass"]
            )
            assert await asyncio.wait_for(replacement.wait(), 5) == 0
            assert replacement._settled
            assert store.reserved_bytes == 0
            await asyncio.to_thread(store.cleanup_staging, fence)
            assert store.capacity_used() == 0
        finally:
            release.set()
