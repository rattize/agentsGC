"""Observe remaining native accounting and progress-monitoring behavior."""

from __future__ import annotations

import asyncio
import sys
import threading
import time

import pytest

from studio.backends.paths import spawn_worker, write_artifact
from studio.contracts.runtime import RuntimeFault
from tests.integration.support import base_config
from tests.integration.test_recheck5_regressions import _build_app
from tests.integration.test_recheck12_regressions import _wait_until


async def test_ah01_staging_write_after_baseline_disappears_from_capacity(tmp_path, monkeypatch):
    app = _build_app(tmp_path, config=base_config(limits={
        "store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 100,
    }))
    store = app.state.container.objects
    tree_bytes = store._tree_bytes
    begin_native_output = store._begin_native_output
    baseline_read, finish_baseline = threading.Event(), threading.Event()
    quota_reserved, finish_lease = threading.Event(), threading.Event()
    first_fence, second_fence = "ah01-first", "ah01-second"
    first = store.staging_path(first_fence)

    def hold_after_baseline(path):
        total = tree_bytes(path)
        if path == first and not baseline_read.is_set():
            baseline_read.set()
            assert finish_baseline.wait(5)
        return total

    def hold_before_lease(fence, root):
        if fence == first_fence:
            quota_reserved.set()
            assert finish_lease.wait(5)
        return begin_native_output(fence, root)

    async with app.router.lifespan_context(app):
        store.new_staging(first_fence)
        second = store.new_staging(second_fence)
        monkeypatch.setattr(store, "_tree_bytes", hold_after_baseline)
        monkeypatch.setattr(store, "_begin_native_output", hold_before_lease)
        launching = asyncio.create_task(
            spawn_worker(first, [sys.executable, "-I", "-c", "pass"])
        )
        stop = None
        try:
            assert await asyncio.to_thread(baseline_read.wait, 2)
            await asyncio.to_thread(write_artifact, first, "prepared.bin", b"x" * 40)
            assert store.capacity_used() == 40
            finish_baseline.set()
            assert await asyncio.to_thread(quota_reserved.wait, 2)
            assert store.reserved_bytes == 60 and store.capacity_used() == 60
            await asyncio.to_thread(write_artifact, second, "another.bin", b"y" * 40)
            assert store.capacity_used() == 100
            charged = tree_bytes(first) + tree_bytes(second) + store.reserved_bytes
            assert charged == 140
            print("100 B cap: reported 100 B, 80 B on disk and 60 B reserved")
            stop = asyncio.create_task(store.stop_native_async(first_fence))
            await _wait_until(lambda: store._native_stop_requested(first_fence))
        finally:
            finish_baseline.set()
            finish_lease.set()
        with pytest.raises(RuntimeFault):
            await asyncio.wait_for(launching, 5)
        assert stop is not None
        await asyncio.wait_for(stop, 5)
        await asyncio.to_thread(store.cleanup_staging, first_fence)
        await asyncio.to_thread(store.cleanup_staging, second_fence)
        assert store.capacity_used() == 0


async def test_ah02_live_native_monitor_walk_blocks_event_loop(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    tree_bytes = store._tree_bytes
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    delay = loop.create_future()
    sampled = False

    def slow_live_scan(path):
        nonlocal sampled
        if threading.get_ident() == loop_thread and not sampled:
            sampled = True
            started = time.monotonic()
            loop.call_soon(lambda: delay.set_result(time.monotonic() - started))
            time.sleep(0.35)
        return tree_bytes(path)

    async with app.router.lifespan_context(app):
        staging = store.new_staging("ah02-monitor")
        monkeypatch.setattr(store, "_tree_bytes", slow_live_scan)
        worker = await spawn_worker(
            staging, [sys.executable, "-I", "-c", "import time; time.sleep(0.5)"]
        )
        assert await asyncio.wait_for(worker.wait(), 5) == 0
        lag = await asyncio.wait_for(delay, 1)
        assert lag >= 0.30
        print(f"running native worker's monitor delayed another ready callback by {lag:.3f}s")
