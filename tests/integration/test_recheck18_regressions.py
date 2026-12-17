"""Regressions for AI01 native/private-input capacity and AI02 sync cleanup order.

Disposable stores, isolated native processes, the loopback ASGI client and the
standard fake/mock runtime only.  No real GPU, model weight, credential or
external service is used.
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
from studio.contracts.runtime import RuntimeFault
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from studio.storage.objects import StorageError
from tests.integration.support import base_config
from tests.integration.test_recheck5_regressions import _build_app
from tests.integration.test_recheck12_regressions import _wait_until
from tests.integration.test_recheck14_regressions import _install_grant_observer


CHILD_SLEEP_MARKER = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(float(sys.argv[2]))
"""


async def _callback_lag(loop: asyncio.AbstractEventLoop) -> float:
    future: asyncio.Future[float] = loop.create_future()
    started = time.monotonic()
    loop.call_soon(lambda: future.set_result(time.monotonic() - started))
    return await future


def _pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# ---------------------------------------------------------------------------
# AI01 — private input copy and native exclusion share one capacity boundary
# ---------------------------------------------------------------------------
async def test_ai01_private_inputs_rejected_after_native_switch_and_third_party_capped(
    tmp_path, monkeypatch
):
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 40}
        ),
    )
    store = app.state.container.objects
    fence = "ai01-native-first"
    first = store.staging_path(fence)
    source = tmp_path / "original.bin"
    source.write_bytes(b"x" * 60)
    real_begin = store._begin_native_output
    reserved, permit_lease = threading.Event(), threading.Event()

    def hold_before_lease(name, root):
        if name == fence:
            reserved.set()
            assert permit_lease.wait(5)
        return real_begin(name, root)

    monkeypatch.setattr(store, "_begin_native_output", hold_before_lease)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        second = store.new_staging("ai01-independent")
        launching = asyncio.create_task(
            spawn_worker(first, [sys.executable, "-I", "-c", "pass"])
        )
        stop = None
        try:
            assert await asyncio.to_thread(reserved.wait, 2)
            assert store.native_active_for(fence)
            assert store.capacity_used() == 40
            with pytest.raises(StorageError) as fault:
                await asyncio.to_thread(
                    store.private_inputs,
                    fence,
                    {"00000000-0000-4000-8000-000000000001": source},
                )
            assert fault.value.code == "INTERNAL"
            assert not (first / "inputs").exists()
            assert store.capacity_used() == 40
            # Native reserved 40 B; the independent fence may use the exact
            # remaining 60 B but no operation may cross the 100 B budget.
            await asyncio.to_thread(write_artifact, second, "another.bin", b"y" * 60)
            assert store.capacity_used() == 100
            assert store.reserved_bytes == 40
            with pytest.raises(RuntimeFault) as over:
                await asyncio.to_thread(write_artifact, second, "extra.bin", b"z")
            assert over.value.code == "DISK_FULL"
            assert not (second / "extra.bin").exists()
            stop = asyncio.create_task(store.stop_native_async(fence))
            await _wait_until(lambda: store._native_stop_requested(fence), 2)
        finally:
            permit_lease.set()
        with pytest.raises(RuntimeFault):
            await asyncio.wait_for(launching, 5)
        assert stop is not None
        await asyncio.wait_for(stop, 5)
        await asyncio.to_thread(store.cleanup_staging, fence)
        await asyncio.to_thread(store.cleanup_staging, second.name)
        assert store.capacity_used() == 0 and not store.native_active
        # Capacity recovered for a fresh writer/handoff.
        fresh = store.new_staging("ai01-handoff")
        await asyncio.to_thread(write_artifact, fresh, "fresh.bin", b"h" * 40)
        assert store.capacity_used() == 40
        await asyncio.to_thread(store.cleanup_staging, fresh.name)
        assert store.capacity_used() == 0


async def test_ai01_in_progress_private_input_copy_is_counted_before_native_switch(
    tmp_path, monkeypatch
):
    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 40}
        ),
    )
    store = app.state.container.objects
    fence = "ai01-copy-first"
    first = store.staging_path(fence)
    source = tmp_path / "original.bin"
    source.write_bytes(b"x" * 60)
    real_settle = store._settle_rename
    commit_entered, release_commit = threading.Event(), threading.Event()
    asset_id = "00000000-0000-4000-8000-000000000002"

    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        second = store.new_staging("ai01-copy-second")

        def hold_copy_commit(reservation, size, temp, destination):
            if (
                Path(destination) == first / "inputs" / asset_id
                and not commit_entered.is_set()
            ):
                commit_entered.set()
                assert release_commit.wait(5)
            return real_settle(reservation, size, temp, destination)

        monkeypatch.setattr(store, "_settle_rename", hold_copy_commit)
        writer = asyncio.create_task(
            asyncio.to_thread(store.private_inputs, fence, {asset_id: source})
        )
        try:
            assert await asyncio.to_thread(commit_entered.wait, 2)
            launch = asyncio.create_task(
                spawn_worker(first, [sys.executable, "-I", "-c", "pass"])
            )
            await asyncio.sleep(0.05)
            assert not store._native_reservations
            assert not launch.done()
            release_commit.set()
            copies = await asyncio.wait_for(writer, 5)
            assert copies[asset_id].stat().st_size == 60
            worker = await asyncio.wait_for(launch, 5)
            assert worker._baseline == 60
            assert store.reserved_bytes == 100
            assert store.capacity_used() == 100
            with pytest.raises(RuntimeFault) as over:
                await asyncio.to_thread(write_artifact, second, "nope.bin", b"n")
            assert over.value.code == "DISK_FULL"
            assert await asyncio.wait_for(worker.wait(), 5) == 0
            assert store.usage() == 60 and store.reserved_bytes == 0
            assert store.capacity_used() == 60
        finally:
            release_commit.set()
        await asyncio.to_thread(store.cleanup_staging, fence)
        await asyncio.to_thread(store.cleanup_staging, second.name)
        assert store.capacity_used() == 0
        assert not store.native_active


async def test_ai01_cancel_while_private_copy_blocks_native_switch_cleans_and_hands_off(
    tmp_path, monkeypatch
):
    from pathlib import Path

    app = _build_app(
        tmp_path,
        config=base_config(
            limits={"store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 40}
        ),
    )
    core = app.state.container
    store = core.objects
    grants = _install_grant_observer(monkeypatch)
    fence = "ai01-cancel-copy"
    first = store.staging_path(fence)
    child_marker = tmp_path / "ai01-child.started"
    source = tmp_path / "original.bin"
    source.write_bytes(b"x" * 60)
    asset_id = "00000000-0000-4000-8000-000000000003"
    real_settle = store._settle_rename
    commit_entered, release_commit = threading.Event(), threading.Event()

    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        second = store.new_staging("ai01-cancel-second")

        def hold_copy_commit(reservation, size, temp, destination):
            if (
                Path(destination) == first / "inputs" / asset_id
                and not commit_entered.is_set()
            ):
                commit_entered.set()
                assert release_commit.wait(5)
            return real_settle(reservation, size, temp, destination)

        monkeypatch.setattr(store, "_settle_rename", hold_copy_commit)
        writer = asyncio.create_task(
            asyncio.to_thread(store.private_inputs, fence, {asset_id: source})
        )
        launch = None
        stop = None
        try:
            assert await asyncio.to_thread(commit_entered.wait, 2)
            launch = asyncio.create_task(
                spawn_worker(
                    first,
                    [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(child_marker), "30"],
                )
            )
            await _wait_until(lambda: fence in store._native_launches, 2)
            await asyncio.sleep(0.05)
            stop = asyncio.create_task(store.stop_native_async(fence))
            await _wait_until(lambda: store._native_stop_requested(fence), 2)
            assert not launch.done() and not stop.done()
            assert grants == [] and not child_marker.exists()
        finally:
            release_commit.set()
        await asyncio.wait_for(writer, 5)
        with pytest.raises(RuntimeFault) as fault:
            await asyncio.wait_for(launch, 5)
        assert fault.value.code == "INTERNAL"
        await asyncio.wait_for(stop, 5)
        assert grants == [] and not child_marker.exists()
        await asyncio.to_thread(store.cleanup_staging, fence)
        await asyncio.to_thread(store.cleanup_staging, second.name)
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        # Handoff after cancellation is clean and capacity is available.
        fresh = store.new_staging("ai01-cancel-handoff")
        await asyncio.to_thread(write_artifact, fresh, "fresh.bin", b"h" * 40)
        assert store.capacity_used() == 40
        await asyncio.to_thread(store.cleanup_staging, fresh.name)
        assert store.capacity_used() == 0


# ---------------------------------------------------------------------------
# AI02 — synchronous cleanup waits for real monitor I/O without early release
# ---------------------------------------------------------------------------
async def test_ai02_sync_cleanup_waits_for_monitor_io_and_keeps_loop_and_handoff(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    fence = "ai02-wait-monitor"
    marker = tmp_path / "ai02-child.started"
    real_tree = store._tree_bytes
    entered, release = threading.Event(), threading.Event()
    armed = {"value": False}
    threads: list[int] = []

    def hold_scan(path):
        if armed["value"] and path == store.staging_path(fence):
            armed["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(5)
        return real_tree(path)

    monkeypatch.setattr(store, "_tree_bytes", hold_scan)
    async with app.router.lifespan_context(app):
        staging = store.new_staging(fence)
        worker = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", CHILD_SLEEP_MARKER, str(marker), "30"],
        )
        cleanup = None
        try:
            await _wait_until(marker.exists, 5)
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 2)
            assert threads and threads[0] != loop_thread
            assert core.store_io.has_inflight(fence)
            cleanup = asyncio.create_task(
                asyncio.to_thread(store.cleanup_staging, fence)
            )
            await asyncio.sleep(0.1)
            assert not cleanup.done()
            assert not worker._settled and staging.exists()
            assert store.reserved_bytes > 0 and store.native_active_for(fence)
            assert core.store_io.has_inflight(fence)
            assert await asyncio.wait_for(_callback_lag(loop), 2) < 0.2
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
        finally:
            release.set()
        assert cleanup is not None
        await asyncio.wait_for(cleanup, 5)
        assert await asyncio.wait_for(core.store_io.wait(5), 5)
        await _wait_until(lambda: _pid_gone(int(marker.read_text())), 5)
        assert worker._settled and not worker._killed
        assert not staging.exists()
        assert not store.native_active and store.reserved_bytes == 0
        assert store.capacity_used() == 0
        assert not core.store_io.has_inflight(fence)
        assert not list(store.native_dir.iterdir())
        # Reuse the same fence name for a fresh worker; the old monitor result
        # has no effect on the new owner and handoff capacity is available.
        replacement_staging = store.new_staging(fence)
        replacement = await spawn_worker(
            replacement_staging, [sys.executable, "-I", "-c", "pass"]
        )
        assert await asyncio.wait_for(replacement.wait(), 5) == 0
        assert not worker._killed
        await asyncio.to_thread(store.cleanup_staging, fence)
        assert store.capacity_used() == 0
