"""Regressions for the AE01-AE02 remediation using disposable stores."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.support import GPU_IMAGE_MODELS, OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png, _wait_until
from tests.integration.test_recheck13_regressions import (
    _install_fsync_gate,
    _install_lease_touch_gate,
)


CHILD_MARKER = """
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(30)
"""


def _install_grant_observer(monkeypatch):
    grants: list[bytes] = []
    real_write_all = storage._write_all

    def observe(fd, data):
        if data == b"L":
            grants.append(data)
        return real_write_all(fd, data)

    monkeypatch.setattr(storage, "_write_all", observe)
    return grants


def _install_stop_observer(monkeypatch, store, stopping: asyncio.Event):
    original_stop = store.stop_native_async

    async def observe_stop(fence):
        stopping.set()
        await original_stop(fence)

    monkeypatch.setattr(store, "stop_native_async", observe_stop)


def _install_gate(monkeypatch, store, stage: str):
    if stage == "permit":
        hold, entered, release, _threads = _install_fsync_gate(store)
        monkeypatch.setattr(os, "fsync", hold)
    else:
        hold, entered, release, _threads = _install_lease_touch_gate(store)
        monkeypatch.setattr(Path, "touch", hold)
    return entered, release


@pytest.mark.parametrize("stage", ["lease", "permit"])
async def test_ae01_cancel_before_grant_suppresses_grant_and_child(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "child.started"
    original_run = core.adapters["mock"].run
    grants = _install_grant_observer(monkeypatch)
    stopping = asyncio.Event()
    _install_stop_observer(monkeypatch, store, stopping)
    entered, release = _install_gate(monkeypatch, store, stage)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("cancelled adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, f"ae01-cancel-{stage}")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert not grants and not marker.exists()
            assert store.native_active and store.reserved_bytes > 0
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code in (200, 202)
            assert response.json()["state"] == "CANCELLING"
            await core.dispatcher.tick()
            await asyncio.wait_for(stopping.wait(), 2)
            assert not grants and not marker.exists()
            assert store.native_active and store.reserved_bytes > 0
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
        assert grants == []
        assert not marker.exists()
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]

        monkeypatch.setattr(core.adapters["mock"], "run", original_run)
        following = await _submit_async(api, f"ae01-after-cancel-{stage}")
        await core.dispatcher.tick()
        after = await _wait_terminal_async(api, following)
        assert after["state"] == "SUCCEEDED" and after["artifact_ids"]


@pytest.mark.parametrize("stage", ["lease", "permit"])
async def test_ae01_deadline_before_grant_suppresses_grant_and_child(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "child.started"
    grants = _install_grant_observer(monkeypatch)
    stopping = asyncio.Event()
    _install_stop_observer(monkeypatch, store, stopping)
    entered, release = _install_gate(monkeypatch, store, stage)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("timed out adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, f"ae01-timeout-{stage}")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await asyncio.wait_for(stopping.wait(), 4)
            assert not grants and not marker.exists()
            assert store.native_active and store.reserved_bytes > 0
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "TIMEOUT"
        assert final["artifact_ids"] == []
        assert grants == []
        assert not marker.exists()
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


@pytest.mark.parametrize("stage", ["lease", "permit"])
async def test_ae01_shutdown_before_grant_suppresses_grant_child_and_keeps_lock(
    tmp_path, monkeypatch, stage
):
    app = _build_app(tmp_path)
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    marker = tmp_path / "child.started"
    grants = _install_grant_observer(monkeypatch)
    stopping = asyncio.Event()
    _install_stop_observer(monkeypatch, store, stopping)
    entered, release = _install_gate(monkeypatch, store, stage)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        raise AssertionError("shutdown adapter should not continue")

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            job = await _submit_async(api, f"ae01-shutdown-{stage}")
            await core.dispatcher.tick()
            assert await asyncio.to_thread(entered.wait, 5)
            assert not grants and not marker.exists()
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait_for(stopping.wait(), 3)
            await asyncio.sleep(0.1)
            assert not exiting.done()
            assert core._store_lock is not None
            with pytest.raises(StoreLocked):
                Container(core.settings).acquire_store()
            assert not grants and not marker.exists()
            assert store.native_active and store.reserved_bytes > 0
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
    assert not list(store.native_dir.iterdir())
    assert not list(store.staging_dir.iterdir())
    assert store.reserved_bytes == 0

    successor = _build_app(tmp_path)
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        document = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
        assert document.status_code == 200
        body = document.json()
        assert body["state"] == "INTERRUPTED"
        assert body["error"]["code"] == "RESTARTED"
        assert body["artifact_ids"] == []
        following = await _submit_async(api, f"ae01-after-shutdown-{stage}")
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]


async def test_ae01_unconfirmed_cleanup_after_stop_intent_keeps_ownership(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "child.started"
    original_run = core.adapters["mock"].run
    grants = _install_grant_observer(monkeypatch)
    stopping = asyncio.Event()
    _install_stop_observer(monkeypatch, store, stopping)
    hold, entered, release, _threads = _install_fsync_gate(store)
    monkeypatch.setattr(os, "fsync", hold)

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
        job = await _submit_async(api, "ae01-stop-cleanup-failure")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            response = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert response.status_code in (200, 202)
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
        assert list(store.native_dir.iterdir())
        assert core.jobs.free_slots("cpu") == ["cpu:1"]

        fail_cleanup["value"] = False
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not store.native_active and store.reserved_bytes == 0
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert not core.store_io.pending_cleanup
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        monkeypatch.setattr(core.adapters["mock"], "run", original_run)
        following = await _submit_async(api, "ae01-after-cleanup-failure")
        await core.dispatcher.tick()
        result = await _wait_terminal_async(api, following)
        assert result["state"] == "SUCCEEDED" and result["artifact_ids"]


async def test_ae01_authorized_stop_reaps_child_and_keeps_evidence_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    marker = tmp_path / "child.pid"
    grants = _install_grant_observer(monkeypatch)

    async def run(plan, emit):
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", CHILD_MARKER, str(marker)],
        )
        await asyncio.Future()

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ae01-authorized-stop")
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
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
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


# ---------------------------------------------------------------------------
# AE02 — observation-error recovery is independent of unrelated cleanup
# ---------------------------------------------------------------------------
async def test_ae02_status_error_recovers_while_unrelated_upload_is_pending(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path, config=base_config(models=GPU_IMAGE_MODELS))
    core = app.state.container
    monkeypatch.setattr(core.dispatcher, "start", lambda: None)
    store = core.objects
    original_status = core.runtime.status
    original_unlink = os.unlink
    status_calls = {"count": 0}
    blocked = True

    async def observe():
        status_calls["count"] += 1
        if status_calls["count"] == 1:
            raise RuntimeError("fixture status read failure")
        return await original_status()

    def unlink(path, *, dir_fd=None):
        if blocked and Path(path).parent == store.incoming_dir:
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return original_unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(core.runtime, "status", observe)
        monkeypatch.setattr(os, "unlink", unlink)
        assert (await _upload_png(api, "ae02-upload")).status_code == 201
        pending, = core.store_io.pending_cleanup
        assert pending.startswith("assets:import:")
        retained, = store.incoming_dir.iterdir()
        job = await _submit_async(api, "ae02-waits-for-gpu")
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert status_calls["count"] == 1
        assert core.dispatcher._gpu_quarantined is True
        assert core.jobs.state_of(job) == "QUEUED"
        assert not core.dispatcher._quarantined_jobs and not store.native_active
        assert core.jobs.free_slots("gpu") == ["gpu:0"]

        # The next healthy observation clears the observation-only gate even
        # though the unrelated upload cleanup stays pending.
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        result = await _wait_terminal_async(api, job)
        assert result["state"] == "SUCCEEDED" and result["artifact_ids"]
        assert status_calls["count"] >= 2
        assert core.dispatcher._gpu_quarantined is False
        assert core.store_io.pending_cleanup == {pending}
        assert retained.exists()

        blocked = False
        for _ in range(2):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not core.store_io.pending_cleanup
        assert not retained.exists()
        assert core.jobs.free_slots("gpu") == ["gpu:0"]


async def test_ae02_status_recovery_holds_for_unverified_gpu_fence_and_db_busy(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path, config=base_config(models=GPU_IMAGE_MODELS))
    core = app.state.container
    dispatcher = core.dispatcher
    monkeypatch.setattr(dispatcher, "start", lambda: None)
    dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    store = core.objects
    real_remove = storage._force_rmtree
    ordinary_run = core.adapters["mock"].run
    original_status = core.runtime.status
    fail_once = {"value": False, "consumed": False}
    calls = {"count": 0}
    retired = {"path": None}
    failing = {"enabled": True}

    async def observe():
        calls["count"] += 1
        if fail_once["value"]:
            fail_once["value"] = False
            fail_once["consumed"] = True
            raise RuntimeError("fixture status read failure")
        return await original_status()

    def cleanup(path):
        if failing["enabled"] and path == retired["path"]:
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return real_remove(path)

    async def fail_first(plan, emit):
        if retired["path"] is None:
            retired["path"] = store.native_dir / (
                storage.RETIRED_NATIVE_PREFIX + plan.fence
            )
            payload = json.dumps([["accepted", "78"], ["inputs/invalid", "79"]])
            worker = await spawn_worker(
                plan.staging,
                [sys.executable, "-I", "-c", FRAME_WRITER, payload, "0"],
            )
            await worker.wait()
            raise AssertionError("invalid native frame should fail")
        return await ordinary_run(plan, emit)

    with (
        patch.object(core.adapters["mock"], "run", fail_first),
        patch.object(storage, "_force_rmtree", cleanup),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            monkeypatch.setattr(core.runtime, "status", observe)
            try:
                broken = await _submit_async(api, "ae02-gpu-broken")
                await dispatcher.tick()
                final = await _wait_terminal_async(api, broken)
                assert final["state"] == "FAILED"
                assert final["error"]["code"] == "CLEANUP_UNVERIFIED"
                await asyncio.wait_for(dispatcher.drain(), 5)
                fence, = core.store_io.pending_cleanup
                assert core.jobs.free_slots("gpu") == []
                assert dispatcher._gpu_quarantined is True

                # A temporary observation failure must not clear the gate; the
                # next healthy IDLE observation still waits for this GPU
                # fence's cleanup and durable SQLite release.
                fail_once["value"] = True
                following = await _submit_async(api, "ae02-gpu-following")
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert fail_once["consumed"]
                assert dispatcher._gpu_quarantined is True
                for _ in range(2):
                    await dispatcher.tick()
                    await asyncio.wait_for(dispatcher.drain(), 5)
                assert dispatcher._gpu_quarantined is True
                assert core.store_io.pending_cleanup == {fence}
                assert core.jobs.free_slots("gpu") == []
                assert core.jobs.state_of(following) == "QUEUED"

                failing["enabled"] = False
                with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    await dispatcher.tick()
                    await asyncio.wait_for(dispatcher.drain(), 5)
                    assert not core.store_io.pending_cleanup
                    await dispatcher.tick()
                    await asyncio.wait_for(dispatcher.drain(), 5)
                    assert dispatcher._gpu_quarantined is True
                    assert core.jobs.free_slots("gpu") == []
                    assert core.jobs.state_of(following) == "QUEUED"
                    writer.rollback()
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert core.jobs.free_slots("gpu") == ["gpu:0"]
                assert dispatcher._gpu_quarantined is False
                result = await _wait_terminal_async(api, following)
                assert result["state"] == "SUCCEEDED" and result["artifact_ids"]
            finally:
                failing["enabled"] = False
