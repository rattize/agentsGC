"""Observe child-stop ordering during direct native cleanup."""

from __future__ import annotations

import asyncio
import os
import select
import sys
import threading

import pytest

from studio.backends.paths import spawn_worker
from tests.integration.test_recheck5_regressions import _build_app, _client, _submit_async, _wait_terminal_async
from tests.integration.test_recheck12_regressions import _wait_until


@pytest.mark.parametrize("mode", ["direct", "async"])
async def test_aj01_stop_signal_relative_to_monitor_io(tmp_path, monkeypatch, mode):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    fence = "aj01-direct-cleanup"
    staging = store.staging_path(fence)
    marker = tmp_path / "child.pid"
    original_scan = store._tree_bytes
    entered, resume, cleanup_waiting = threading.Event(), threading.Event(), threading.Event()
    armed = False

    def hold_scan(path):
        if armed and path == staging and not entered.is_set():
            entered.set()
            assert resume.wait(5)
        return original_scan(path)

    monkeypatch.setattr(store, "_tree_bytes", hold_scan)
    async with app.router.lifespan_context(app):
        store.new_staging(fence)
        worker = await spawn_worker(staging, [
            sys.executable, "-I", "-c",
            "import os,sys,time; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)",
            str(marker),
        ])
        original_wait = type(worker)._wait_monitor_idle

        def observe_wait(process):
            if process is worker:
                cleanup_waiting.set()
            return original_wait(process)

        monkeypatch.setattr(type(worker), "_wait_monitor_idle", observe_wait)
        await _wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
        child = os.pidfd_open(int(marker.read_text()))
        cleanup = None
        try:
            armed = True
            assert await asyncio.to_thread(entered.wait, 2)
            if mode == "direct":
                cleanup = asyncio.create_task(asyncio.to_thread(store.cleanup_staging, fence))
                assert await asyncio.to_thread(cleanup_waiting.wait, 2)
                await asyncio.sleep(0.20)
                assert worker._control_fd is not None and not select.select([child], [], [], 0)[0]
                print("direct cleanup waited for monitor I/O; after 200 ms, stop pipe still open and child alive")
            else:
                cleanup = asyncio.create_task(store.stop_native_async(fence))
                ready, _, _ = await asyncio.to_thread(select.select, [child], [], [], 2)
                assert ready == [child] and worker._control_fd is None
                print("async stop signalled and reaped child before monitor I/O completed")
            assert not cleanup.done() and store.native_active_for(fence)
        finally:
            resume.set()
            try:
                if cleanup is not None:
                    await asyncio.wait_for(cleanup, 5)
                    assert select.select([child], [], [], 0)[0]
            finally:
                os.close(child)
        if mode == "async":
            await asyncio.to_thread(store.cleanup_staging, fence)
        assert not staging.exists() and not store.native_active_for(fence)
        assert store.reserved_bytes == 0


async def test_qa01_success_is_visible_before_tracked_staging_cleanup_finishes(tmp_path, monkeypatch):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    clean = store.cleanup_staging
    entered, release = threading.Event(), threading.Event()
    fences = []

    def hold(fence):
        fences.append(fence)
        entered.set()
        assert release.wait(5)
        return clean(fence)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(store, "cleanup_staging", hold)
        job = await _submit_async(api, "qa01-publish-before-cleanup")
        try:
            final = await _wait_terminal_async(api, job)
            assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
            assert await asyncio.to_thread(entered.wait, 2)
            fence, = fences
            assert core.store_io.has_inflight(fence)
        finally:
            release.set()
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not core.store_io.has_inflight(fence)
        assert not (store.staging_dir / fence).exists()
        print("REST SUCCEEDED preceded tracked cleanup; fence was clean after dispatcher drain")
