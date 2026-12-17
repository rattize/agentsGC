"""Regressions for AJ01 direct-cleanup stop ordering and fence reuse.

Disposable stores, isolated real native children, monitor-worker barriers and
the standard loopback app are used.  No GPU, model weight, credential or
external service is touched.
"""

from __future__ import annotations

import asyncio
import os
import select
import sys
import threading
import time

import pytest

from studio.backends.paths import spawn_worker
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from tests.integration.test_recheck5_regressions import _build_app
from tests.integration.test_recheck12_regressions import _wait_until


CHILD_PID_SLEEP = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(30)
"""


async def _callback_lag(loop: asyncio.AbstractEventLoop) -> float:
    future: asyncio.Future[float] = loop.create_future()
    started = time.monotonic()
    loop.call_soon(lambda: future.set_result(time.monotonic() - started))
    return await future


async def test_aj01_direct_cleanup_notifies_stop_before_monitor_wait_and_reuses_fence(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    loop = asyncio.get_running_loop()
    fence = "aj01-direct"
    staging = store.staging_path(fence)
    marker = tmp_path / "aj01-direct.pid"
    real_tree = store._tree_bytes
    entered, resume = threading.Event(), threading.Event()
    armed = {"value": False}
    threads: list[int] = []

    def hold_scan(path):
        total = real_tree(path)
        if armed["value"] and path == staging:
            armed["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert resume.wait(5)
            # Return a stale large value after cleanup has closed this monitor.
            return total + 1000
        return total

    monkeypatch.setattr(store, "_tree_bytes", hold_scan)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        worker = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", CHILD_PID_SLEEP, str(marker)],
        )
        cleanup = None
        child = None
        try:
            await _wait_until(lambda: marker.exists() and marker.stat().st_size > 0, 5)
            child = os.pidfd_open(int(marker.read_text()))
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 2)
            assert threads and threads[0] != threading.get_ident()
            assert core.store_io.has_inflight(fence)
            cleanup = asyncio.create_task(
                asyncio.to_thread(store.cleanup_staging, fence)
            )
            # Stop is delivered and the child is reaped while the monitor walk
            # is still blocked; reservation/staging/flock remain held.
            await _wait_until(lambda: worker._control_fd is None, 3)
            await _wait_until(lambda: worker._process.returncode is not None, 3)
            assert (await asyncio.to_thread(select.select, [child], [], [], 0))[0] == [child]
            await asyncio.sleep(0.1)
            assert not cleanup.done()
            assert not worker._settled and staging.exists()
            assert store.reserved_bytes > 0 and store.native_active_for(fence)
            assert core.store_io.has_inflight(fence)
            assert await asyncio.wait_for(_callback_lag(loop), 2) < 0.2
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
        finally:
            resume.set()
        assert cleanup is not None
        await asyncio.wait_for(cleanup, 5)
        assert await asyncio.wait_for(core.store_io.wait(5), 5)
        assert select.select([child], [], [], 0)[0]
        if child is not None:
            os.close(child)
        assert worker._settled and not worker._killed
        assert not staging.exists()
        assert not store.native_active and store.reserved_bytes == 0
        assert store.capacity_used() == 0
        assert not core.store_io.has_inflight(fence)
        assert not list(store.native_dir.iterdir())
        # The old monitor result (+1000) is invalidated; the same fence name can
        # be reused by a fresh worker and handed off cleanly.
        replacement_staging = store.new_staging(fence)
        replacement = await spawn_worker(
            replacement_staging, [sys.executable, "-I", "-c", "pass"]
        )
        assert await asyncio.wait_for(replacement.wait(), 5) == 0
        await asyncio.sleep(0.05)
        assert not worker._killed
        assert not replacement._killed
        await asyncio.to_thread(store.cleanup_staging, fence)
        assert store.capacity_used() == 0


async def test_aj01_async_stop_signals_before_monitor_wait_and_keeps_control(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    loop = asyncio.get_running_loop()
    fence = "aj01-async"
    staging = store.staging_path(fence)
    marker = tmp_path / "aj01-async.pid"
    real_tree = store._tree_bytes
    entered, resume = threading.Event(), threading.Event()
    armed = {"value": False}
    threads: list[int] = []

    def hold_scan(path):
        total = real_tree(path)
        if armed["value"] and path == staging:
            armed["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert resume.wait(5)
            return total + 1000
        return total

    monkeypatch.setattr(store, "_tree_bytes", hold_scan)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        worker = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", CHILD_PID_SLEEP, str(marker)],
        )
        stop = None
        child = None
        try:
            await _wait_until(lambda: marker.exists() and marker.stat().st_size > 0, 5)
            child = os.pidfd_open(int(marker.read_text()))
            armed["value"] = True
            assert await asyncio.to_thread(entered.wait, 2)
            assert threads and threads[0] != threading.get_ident()
            stop = asyncio.create_task(store.stop_native_async(fence))
            await _wait_until(lambda: worker._control_fd is None, 3)
            await _wait_until(lambda: worker._process.returncode is not None, 3)
            assert (await asyncio.to_thread(select.select, [child], [], [], 0))[0] == [child]
            await asyncio.sleep(0.1)
            assert not stop.done()
            assert not worker._settled and staging.exists()
            assert store.reserved_bytes > 0 and store.native_active_for(fence)
            assert store._native_stop_requested(fence)
            assert await asyncio.wait_for(_callback_lag(loop), 2) < 0.2
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
        finally:
            resume.set()
        assert stop is not None
        await asyncio.wait_for(stop, 5)
        assert select.select([child], [], [], 0)[0]
        if child is not None:
            os.close(child)
        assert worker._settled and not worker._killed
        await asyncio.to_thread(store.cleanup_staging, fence)
        assert await asyncio.wait_for(core.store_io.wait(5), 5)
        assert not staging.exists()
        assert not store.native_active and store.reserved_bytes == 0
        assert store.capacity_used() == 0
        assert not core.store_io.has_inflight(fence)
        # Reuse the same fence after the async stop and stale result.
        replacement_staging = store.new_staging(fence)
        replacement = await spawn_worker(
            replacement_staging, [sys.executable, "-I", "-c", "pass"]
        )
        assert await asyncio.wait_for(replacement.wait(), 5) == 0
        await asyncio.sleep(0.05)
        assert not worker._killed and not replacement._killed
        await asyncio.to_thread(store.cleanup_staging, fence)
        assert store.capacity_used() == 0
