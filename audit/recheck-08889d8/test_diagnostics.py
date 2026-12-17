"""Observe remaining native input-transfer and synchronous cleanup behavior."""

from __future__ import annotations

import asyncio
import sys
import threading
from uuid import uuid4

import pytest

from studio.backends.paths import spawn_worker, write_artifact
from studio.contracts.runtime import RuntimeFault
from studio.core.storelock import StoreLocked
from tests.integration.support import base_config
from tests.integration.test_recheck5_regressions import _build_app
from tests.integration.test_recheck12_regressions import _wait_until


async def test_ai01_private_input_copy_can_exceed_cap_after_native_switch(tmp_path, monkeypatch):
    app = _build_app(tmp_path, config=base_config(limits={
        "store_bytes": 101, "reserve_bytes": 1, "max_job_bytes": 40,
    }))
    store = app.state.container.objects
    fence = "ai01-native"
    first = store.staging_path(fence)
    source = tmp_path / "original.bin"
    source.write_bytes(b"x" * 60)
    begin = store._begin_native_output
    reserved, permit_lease = threading.Event(), threading.Event()

    def hold_before_lease(name, root):
        if name == fence:
            reserved.set()
            assert permit_lease.wait(5)
        return begin(name, root)

    monkeypatch.setattr(store, "_begin_native_output", hold_before_lease)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        second = store.new_staging("ai01-independent")
        launching = asyncio.create_task(spawn_worker(first, [sys.executable, "-I", "-c", "pass"]))
        stop = None
        try:
            assert await asyncio.to_thread(reserved.wait, 2)
            assert store.native_active_for(fence) and store.capacity_used() == 40
            asset_id = str(uuid4())
            copies = await asyncio.to_thread(store.private_inputs, fence, {asset_id: source})
            assert copies[asset_id].stat().st_size == 60 and store.capacity_used() == 40
            await asyncio.to_thread(write_artifact, second, "another.bin", b"y" * 60)
            logical_bytes = store._tree_bytes(first) + store._tree_bytes(second)
            assert logical_bytes == 120 and store.capacity_used() == 100
            print("100 B cap: private input copy hidden after native switch; staging contains 120 B")
            stop = asyncio.create_task(store.stop_native_async(fence))
            await _wait_until(lambda: store._native_stop_requested(fence))
        finally:
            permit_lease.set()
        with pytest.raises(RuntimeFault):
            await asyncio.wait_for(launching, 5)
        assert stop is not None
        await asyncio.wait_for(stop, 5)
        await asyncio.to_thread(store.cleanup_staging, fence)
        await asyncio.to_thread(store.cleanup_staging, second.name)
        assert store.capacity_used() == 0 and not store.native_active


async def test_ai02_sync_cleanup_can_complete_before_monitor_io(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    fence = "ai02-early-cleanup"
    staging = store.staging_path(fence)
    marker = tmp_path / "child.started"
    tree_bytes = store._tree_bytes
    armed = False
    entered, resume = threading.Event(), threading.Event()

    def hold_scan(path):
        if armed and path == staging and not entered.is_set():
            entered.set()
            assert resume.wait(5)
        return tree_bytes(path)

    monkeypatch.setattr(store, "_tree_bytes", hold_scan)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        worker = await spawn_worker(staging, [
            sys.executable, "-I", "-c",
            "import sys,time; from pathlib import Path; Path(sys.argv[1]).touch(); time.sleep(30)",
            str(marker),
        ])
        try:
            await _wait_until(marker.exists)
            armed = True
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.wait_for(asyncio.to_thread(store.cleanup_staging, fence), 2)
            assert not resume.is_set() and core.store_io.has_inflight(fence)
            assert worker._settled and not staging.exists() and store.reserved_bytes == 0
            with pytest.raises(StoreLocked):
                core.release_store()
            print("direct cleanup released staging/reservation during scan; tracked I/O still prevented handoff")
        finally:
            resume.set()
        assert await core.store_io.wait(5)
