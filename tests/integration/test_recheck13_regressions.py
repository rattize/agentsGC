"""Regressions for the AD01-AD04 remediation using disposable stores."""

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
from studio.contracts.runtime import RuntimeFault
from studio.core.config import LimitsSettings
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storeio import StoreIO
from studio.core.storelock import StoreLocked
from studio.storage import objects as storage
from studio.storage.objects import ObjectStore
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.support import GPU_IMAGE_MODELS, OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    PNG_79,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)
from tests.integration.test_recheck12_regressions import _upload_png, _wait_until


# ---------------------------------------------------------------------------
# AD01 — startup upload residue is tracked for same-Core retry, not quarantined
# ---------------------------------------------------------------------------
async def test_ad01_startup_upload_retry_is_tracked_without_quarantine(
    tmp_path, monkeypatch
):
    config = base_config(
        limits={"store_bytes": 3 * len(PNG_79) + 1, "reserve_bytes": 1}
    )
    first = _build_app(tmp_path, config=config)
    store = first.state.container.objects
    real_unlink = os.unlink
    target: dict[str, Path | None] = {"path": None}
    blocked = True
    attempts: list[Path] = []

    def fail_incoming(path, *, dir_fd=None):
        candidate = Path(path)
        if candidate.parent == store.incoming_dir:
            attempts.append(candidate)
            if target["path"] is None:
                target["path"] = candidate
            if blocked and candidate == target["path"]:
                raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", fail_incoming)
    async with first.router.lifespan_context(first), _client(first) as api:
        response = await _upload_png(api, "ad01-first")
        assert response.status_code == 201, response.text
        asset_id = response.json()["id"]
        retained, = store.incoming_dir.iterdir()
        assert target["path"] == retained
        assert first.state.container.store_io.pending_cleanup
    assert retained.exists()

    quarantine = store.quarantine_dir
    quarantine.mkdir(parents=True, exist_ok=True)
    unrelated = quarantine / "unrelated-orphan.bin"
    unrelated.write_bytes(b"")

    previous_attempts = len(attempts)
    successor = _build_app(tmp_path, config=config)
    core = successor.state.container
    core.dispatcher.tick_seconds = 60
    store2 = core.objects
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        assert len(attempts) > previous_attempts and attempts[-1] == retained
        quarantined = store2.quarantine_dir / retained.name
        assert not quarantined.exists()
        assert retained.exists()
        assert unrelated.exists()
        pending = core.store_io.pending_cleanup
        assert len(pending) == 1
        key = next(iter(pending))
        assert key.startswith("assets:import:")
        assert core.store_io.inflight == 0
        assert store2.usage() == 2 * len(PNG_79)
        asset = await api.get(f"/v1/assets/{asset_id}", headers=OPERATOR)
        assert asset.status_code == 200

        # Resending the already published upload while the old temp is still
        # pending is idempotent and uses its own independent operation key.
        replay = await _upload_png(api, "ad01-first")
        assert replay.status_code == 201, replay.text
        assert replay.json()["id"] == asset_id
        assert core.store_io.pending_cleanup == {key}
        assert list(store2.incoming_dir.iterdir()) == [retained]

        # Concurrent new operations cannot consume or quarantine the retained
        # temp; at this tight budget their own placement copies are refused.
        async def new_upload(key_name: str):
            return await _upload_png(api, key_name)

        concurrent = await asyncio.gather(
            new_upload("ad01-concurrent-a"),
            new_upload("ad01-concurrent-b"),
        )
        assert {item.status_code for item in concurrent} <= {201, 503}
        assert list(store2.incoming_dir.iterdir()) == [retained]
        assert core.store_io.pending_cleanup == {key}

        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert core.store_io.pending_cleanup == {key}
        assert retained.exists() and unrelated.exists()
        assert store2.usage() == 2 * len(PNG_79)
        failed = await _upload_png(api, "ad01-before-recovery")
        assert failed.status_code == 503 and failed.json()["code"] == "DISK_FULL"
        assert list(store2.incoming_dir.iterdir()) == [retained]

        blocked = False
        for _ in range(2):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not core.store_io.pending_cleanup
        assert not retained.exists() and not quarantined.exists()
        assert unrelated.exists()
        assert store2.usage() == len(PNG_79)
        assert (await api.get(f"/v1/assets/{asset_id}", headers=OPERATOR)).status_code == 200
        following = await _upload_png(api, "ad01-after-recovery")
        assert following.status_code == 201, following.text
        assert store2.usage() == 2 * len(PNG_79)


async def test_ad01_consecutive_retry_failures_and_sqlite_busy(tmp_path, monkeypatch):
    config = base_config(
        limits={"store_bytes": 3 * len(PNG_79) + 1, "reserve_bytes": 1}
    )
    first = _build_app(tmp_path, config=config)
    store = first.state.container.objects
    real_unlink = os.unlink
    target: dict[str, Path | None] = {"path": None}
    failures = {"remaining": 1}

    def fail_incoming(path, *, dir_fd=None):
        candidate = Path(path)
        if candidate.parent == store.incoming_dir:
            if target["path"] is None:
                target["path"] = candidate
            if candidate == target["path"] and failures["remaining"] > 0:
                failures["remaining"] -= 1
                raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", fail_incoming)
    async with first.router.lifespan_context(first), _client(first) as api:
        assert (await _upload_png(api, "ad01-retry-first")).status_code == 201
        retained, = store.incoming_dir.iterdir()
        assert failures["remaining"] == 0

    # Startup attempt and the first tick both fail consecutively; pending is
    # retained and capacity stays charged until the successful retry.
    failures["remaining"] = 2
    successor = _build_app(tmp_path, config=config)
    core = successor.state.container
    core.dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    store2 = core.objects
    async with successor.router.lifespan_context(successor), _client(successor) as api:
        assert failures["remaining"] == 1
        key, = core.store_io.pending_cleanup
        assert retained.exists() and store2.usage() == 2 * len(PNG_79)
        await core.dispatcher.tick()
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert failures["remaining"] == 0
        assert core.store_io.pending_cleanup == {key} and retained.exists()
        assert store2.usage() == 2 * len(PNG_79)

        # The cleanup retry is worker-thread I/O and resolves even while a
        # SQLite writer is held; the subsequent upload waits only for the
        # writer to yield.
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
            writer.rollback()
        assert not core.store_io.pending_cleanup and not retained.exists()
        assert store2.usage() == len(PNG_79)
        following = await _upload_png(api, "ad01-retry-after")
        assert following.status_code == 201, following.text


# ---------------------------------------------------------------------------
# AD02 — GPU slot release follows the target GPU fence, not global cleanup
# ---------------------------------------------------------------------------
async def _cpu_job_canvas(api, key: str, model_id: str = "mock-audio"):
    return await _submit_async(api, key, model={"id": model_id, "version": "1"})


async def test_ad02_recovered_gpu_slot_ignores_pending_upload_and_cpu_fence(
    tmp_path, monkeypatch
):
    models = [
        {"id": "mock-image", "lane": "gpu", "peak_vram_mib": 1024},
        {"id": "mock-audio"},
    ]
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path, config=base_config(models=models))
    core = app.state.container
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    store = core.objects
    original_run = core.adapters["mock"].run
    real_unlink = os.unlink
    blocked_unlink = True
    failing_paths: set[Path] = set()
    cpu_retired: dict[str, Path | None] = {"path": None}
    cpu_fence: dict[str, str | None] = {"value": None}
    flags = {"cpu": False, "gpu": False}

    def fail_unlink(path, *, dir_fd=None):
        if blocked_unlink and Path(path).parent == store.incoming_dir:
            raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    def cleanup(path):
        if path in failing_paths:
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return real_remove(path)

    real_remove = storage._force_rmtree

    async def run(plan, emit):
        if plan.lane != "gpu" and flags["cpu"]:
            flags["cpu"] = False
            cpu_fence["value"] = plan.fence
            retired = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + plan.fence)
            cpu_retired["path"] = retired
            failing_paths.add(retired)
            payload = json.dumps([["accepted", "78"], ["inputs/invalid", "79"]])
            worker = await spawn_worker(
                plan.staging,
                [sys.executable, "-I", "-c", FRAME_WRITER, payload, "0"],
            )
            await worker.wait()
            raise AssertionError("invalid native frame should fail")
        if plan.lane == "gpu" and flags["gpu"]:
            flags["gpu"] = False
            raise RuntimeFault("CLEANUP_UNVERIFIED", "fixture recovery fault")
        return await original_run(plan, emit)

    with (
        patch.object(core.adapters["mock"], "run", run),
        patch.object(storage, "_force_rmtree", cleanup),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            try:
                monkeypatch.setattr(os, "unlink", fail_unlink)
                assert (await _upload_png(api, "ad02-upload")).status_code == 201
                upload_pending, = core.store_io.pending_cleanup
                assert upload_pending.startswith("assets:import:")

                broken = await _submit_async(api, "ad02-gpu-broken")
                flags["gpu"] = True
                await dispatcher.tick()
                broken_final = await _wait_terminal_async(api, broken)
                assert broken_final["state"] == "FAILED"
                assert broken_final["error"]["code"] == "CLEANUP_UNVERIFIED"
                await asyncio.wait_for(dispatcher.drain(), 5)

                # CPU lanes keep scheduling while the GPU gate is quarantined;
                # this unrelated fence's cleanup failure stays pending.  Hold the
                # GPU recovery tick until both failures are present.
                real_start_gpu_tick = dispatcher._start_gpu_tick
                dispatcher._start_gpu_tick = lambda: None
                flags["cpu"] = True
                cpu_job_id = await _cpu_job_canvas(api, "ad02-cpu-fence")
                await dispatcher.tick()
                cpu_final = await _wait_terminal_async(api, cpu_job_id)
                assert cpu_final["state"] == "FAILED"
                assert cpu_final["error"]["code"] == "CLEANUP_UNVERIFIED"
                await asyncio.wait_for(dispatcher.drain(), 5)
                dispatcher._start_gpu_tick = real_start_gpu_tick
                assert cpu_retired["path"] in failing_paths
                assert cpu_fence["value"] is not None
                assert core.store_io.pending_cleanup == {
                    upload_pending,
                    cpu_fence["value"],
                }
                assert (await core.runtime.status())["state"] == "IDLE"
                following = await _submit_async(api, "ad02-gpu-following")

                # The broken GPU fence is clean; one tick must release gpu:0,
                # clear the scoped quarantine, and let the next GPU job succeed
                # while the upload retry and CPU fence cleanup stay pending.
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                result = await _wait_terminal_async(api, following)
                assert result["state"] == "SUCCEEDED" and result["artifact_ids"]
                assert upload_pending in core.store_io.pending_cleanup
                assert core.jobs.free_slots("gpu") == ["gpu:0"]
                assert core.jobs.free_slots("cpu") == ["cpu:1"]
                assert core.store_io.pending_cleanup == {
                    upload_pending,
                    cpu_fence["value"],
                }
                assert cpu_retired["path"] is not None and cpu_retired["path"].exists()

                # Resolve both unrelated pending cleanups and verify the CPU slot
                # is then recovered on its own fence as well.
                failing_paths.clear()
                blocked_unlink = False
                for _ in range(2):
                    await dispatcher.tick()
                    await asyncio.wait_for(dispatcher.drain(), 5)
                assert not core.store_io.pending_cleanup
                assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
                assert core.jobs.free_slots("gpu") == ["gpu:0"]
                assert not list(store.incoming_dir.iterdir())
            finally:
                failing_paths.clear()
                blocked_unlink = False


async def test_ad02_unverified_gpu_fence_and_sqlite_busy_keep_quarantine(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path, config=base_config(models=GPU_IMAGE_MODELS))
    core = app.state.container
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    store = core.objects
    real_remove = storage._force_rmtree
    ordinary_run = core.adapters["mock"].run
    retired = {"path": None}
    failing = {"enabled": True}

    def cleanup(path):
        if failing["enabled"] and path == retired["path"]:
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return real_remove(path)

    async def fail_first(plan, emit):
        if retired["path"] is None:
            retired["path"] = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + plan.fence)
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
            broken = await _submit_async(api, "ad02-gpu-broken-fence")
            await dispatcher.tick()
            final = await _wait_terminal_async(api, broken)
            assert final["state"] == "FAILED"
            assert final["error"]["code"] == "CLEANUP_UNVERIFIED"
            await asyncio.wait_for(dispatcher.drain(), 5)
            fence, = core.store_io.pending_cleanup
            assert core.jobs.free_slots("gpu") == []
            assert dispatcher._gpu_quarantined is True
            following = await _submit_async(api, "ad02-gpu-after-unverified")
            for _ in range(2):
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
            assert dispatcher._gpu_quarantined is True
            assert core.store_io.pending_cleanup == {fence}
            assert core.jobs.free_slots("gpu") == []
            assert core.jobs.state_of(following) == "QUEUED"

            # Once the target GPU fence cleanup succeeds, the durable release
            # still waits for the SQLite writer while quarantine stays held.
            failing["enabled"] = False
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert not core.store_io.pending_cleanup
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


# ---------------------------------------------------------------------------
# AD03 — completed cleanup history and same-key waiters
# ---------------------------------------------------------------------------
async def test_ad03_completed_uploads_do_not_retain_cleanup_history(tmp_path):
    count = 120
    app = _build_app(
        tmp_path,
        config=base_config(limits={"import_per_minute": count + 1}),
    )
    core = app.state.container
    tracker = core.store_io
    async with app.router.lifespan_context(app), _client(app) as api:
        for index in range(count):
            response = await _upload_png(api, f"ad03-upload-{index}")
            assert response.status_code == 201, response.text
        assert await tracker.wait(5)
        assert not tracker.pending_cleanup and tracker.inflight == 0
        assert not list(core.objects.incoming_dir.iterdir())
        assert not tracker._cleanup_generation
        assert not tracker._last_cleanup_result
        assert not tracker._cleanup_waiters
        assert not tracker._callbacks


async def test_ad03_same_key_waiters_share_one_cleanup_pass_and_history_is_released(
    tmp_path,
):
    store = ObjectStore(tmp_path, LimitsSettings())
    store.ensure_layout()
    tracker = StoreIO(store)
    key = "assets:import:ad03-waiters"
    entered, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def callback():
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(5)

    tracker.cleanup(key, callback)
    assert await asyncio.to_thread(entered.wait, 2)
    waiters = [asyncio.create_task(tracker.cleanup_fence(key)) for _ in range(2)]
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(asyncio.gather(*waiters), 5)
    assert len(calls) == 1
    assert not tracker.pending_cleanup and tracker.inflight == 0
    assert not tracker._cleanup_generation
    assert not tracker._last_cleanup_result
    assert not tracker._cleanup_waiters
    assert not tracker._callbacks

    retry_key = "assets:import:ad03-retries"
    attempts = {"count": 0}

    def failing_then_ok():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise OSError(errno.EIO, "fixture cleanup failure")

    tracker.cleanup(retry_key, failing_then_ok)
    assert await tracker.wait(5)
    assert attempts["count"] == 1
    assert tracker.pending_cleanup == {retry_key}
    assert not tracker._cleanup_generation and not tracker._last_cleanup_result
    with pytest.raises(OSError):
        await tracker.cleanup_fence(retry_key)
    assert attempts["count"] == 2
    assert tracker.pending_cleanup == {retry_key}
    assert not tracker._cleanup_generation and not tracker._last_cleanup_result
    await tracker.cleanup_fence(retry_key)
    assert attempts["count"] == 3
    assert not tracker.pending_cleanup
    assert not tracker._cleanup_generation and not tracker._last_cleanup_result
    assert not tracker._cleanup_waiters and not tracker._callbacks


# ---------------------------------------------------------------------------
# AD04 — native lease creation/permission I/O is tracked off the event loop
# ---------------------------------------------------------------------------
def _install_fsync_gate(store):
    real_fsync = os.fsync
    entered, release = threading.Event(), threading.Event()
    enabled = {"value": True}
    threads: list[int] = []

    def hold_fsync(fd):
        try:
            target = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            target = None
        if (
            enabled["value"]
            and target is not None
            and target.parent == store.native_dir
            and (target / ".permitted").exists()
        ):
            enabled["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(10)
        return real_fsync(fd)

    return hold_fsync, entered, release, threads


def _install_lease_touch_gate(store):
    real_touch = Path.touch
    entered, release = threading.Event(), threading.Event()
    enabled = {"value": True}
    threads: list[int] = []

    def hold_touch(path, *args, **kwargs):
        if (
            enabled["value"]
            and path.parent.parent == store.native_dir
            and path.name == ".active"
        ):
            enabled["value"] = False
            threads.append(threading.get_ident())
            entered.set()
            assert release.wait(10)
        return real_touch(path, *args, **kwargs)

    return hold_touch, entered, release, threads


@pytest.mark.parametrize("stage", ["lease", "permit"])
async def test_ad04_native_launch_io_off_loop_keeps_rest_and_other_slot_progress(
    tmp_path, monkeypatch, stage
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    original_run = core.adapters["mock"].run

    async def run(plan, emit):
        worker = await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        assert await worker.wait() == 0
        return await original_run(plan, emit)

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        existing = await _upload_png(api, "ad04-existing")
        assert existing.status_code == 201
        existing_id = existing.json()["id"]
        if stage == "permit":
            hold, entered, release, threads = _install_fsync_gate(store)
            monkeypatch.setattr(os, "fsync", hold)
        else:
            hold, entered, release, threads = _install_lease_touch_gate(store)
            monkeypatch.setattr(Path, "touch", hold)
        blocked_job = await _submit_async(api, f"ad04-{stage}-blocked")
        await core.dispatcher.tick()
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != threading.get_ident()
            fence = core.jobs.row(blocked_job)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)
            content = await asyncio.wait_for(
                api.get(f"/v1/assets/{existing_id}/content", headers=OPERATOR), 2
            )
            assert content.status_code == 200 and content.content == PNG_79
            other = await _submit_async(api, f"ad04-{stage}-other-slot")
            await core.dispatcher.tick()
            other_final = await _wait_terminal_async(api, other, timeout=5)
            assert other_final["state"] == "SUCCEEDED"
            current = await api.get(f"/v1/jobs/{blocked_job}", headers=OPERATOR)
            assert current.json()["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            )
        finally:
            release.set()
        final = await _wait_terminal_async(api, blocked_job)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
        # The public terminal state may be visible while the execution task's
        # tracked staging cleanup is still finishing; wait for it explicitly.
        await asyncio.wait_for(core.dispatcher.drain(), 5)
        await _wait_until(lambda: not core.store_io.has_inflight(fence), 5)
        assert not core.store_io.pending_cleanup
        assert not core.store_io.has_inflight(fence)


async def test_ad04_launch_fsync_in_progress_keeps_store_lock_for_handoff(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    original_run = core.adapters["mock"].run

    async def run(plan, emit):
        worker = await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        assert await worker.wait() == 0
        return await original_run(plan, emit)

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    hold, entered, release, threads = _install_fsync_gate(store)
    monkeypatch.setattr(os, "fsync", hold)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            job = await _submit_async(api, "ad04-handoff")
            await core.dispatcher.tick()
            assert await asyncio.to_thread(entered.wait, 5)
            assert threads and threads[0] != threading.get_ident()
            fence = core.jobs.row(job)["fence"]
            assert fence is not None and core.store_io.has_inflight(fence)
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.2)
            assert not exiting.done()
            assert core._store_lock is not None
            successor = Container(core.settings)
            with pytest.raises(StoreLocked):
                successor.acquire_store()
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


async def test_ad04_permission_is_durable_before_grant_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    original_run = core.adapters["mock"].run
    order: list[str] = []
    grant_seen = {"count": 0}
    real_write_all = storage._write_all
    real_permit = store._permit_native_output

    async def run(plan, emit):
        worker = await spawn_worker(plan.staging, [sys.executable, "-I", "-c", "pass"])
        assert await worker.wait() == 0
        return await original_run(plan, emit)

    def permit(output):
        result = real_permit(output)
        assert (output / ".permitted").exists()
        order.append("permit")
        return result

    def write_all(fd, data):
        if data == b"L":
            grant_seen["count"] += 1
            order.append("grant")
            assert any(
                entry.is_dir() and (entry / ".permitted").exists()
                for entry in store.native_dir.iterdir()
            )
        return real_write_all(fd, data)

    monkeypatch.setattr(core.adapters["mock"], "run", run)
    with (
        patch.object(store, "_permit_native_output", permit),
        patch.object(storage, "_write_all", write_all),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            job = await _submit_async(api, "ad04-order")
            await core.dispatcher.tick()
            final = await _wait_terminal_async(api, job)
            assert final["state"] == "SUCCEEDED"
    assert order == ["permit", "grant"] and grant_seen["count"] == 1
