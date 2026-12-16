"""AB02 recovery through the dispatcher with real SQLite and native workers."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import sqlite3
import sys
import threading

import pytest

from studio.backends.paths import spawn_worker
from studio.storage import objects as storage
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)


async def _invalid_native_worker(staging):
    frames = [["accepted", "78"], ["inputs/invalid", "79"]]
    return await spawn_worker(
        staging, [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"]
    )


async def test_ab02_retries_cleanup_and_releases_the_slot_after_sqlite_recovers(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    dispatcher = core.dispatcher
    # The test drives ticks explicitly after the normal startup tick.
    dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    retired = None
    fence = None
    failing = True
    attempts = 0
    entered, resume = threading.Event(), threading.Event()
    release_busy = threading.Event()
    remove = storage._force_rmtree
    release_slot = core.jobs.release_slot
    ordinary_run = core.adapters["mock"].run

    def intermittent_remove(path):
        nonlocal attempts
        if path == retired:
            attempts += 1
            if failing:
                raise OSError(errno.EMFILE, "fixture cleanup failure")
            entered.set()
            assert resume.wait(8)
        return remove(path)

    def observe_release(job_id):
        try:
            release_slot(job_id)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            release_busy.set()
            raise

    async def run(plan, emit):
        nonlocal retired, fence
        if fence is not None:
            return await ordinary_run(plan, emit)
        fence = plan.fence
        retired = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fence)
        worker = await _invalid_native_worker(plan.staging)
        await worker.wait()
        raise AssertionError("the invalid frame should fail")

    monkeypatch.setattr(storage, "_force_rmtree", intermittent_remove)
    monkeypatch.setattr(core.jobs, "release_slot", observe_release)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        try:
            job = await _submit_async(api, "ab02-native-cleanup")
            await dispatcher.tick()
            final = await _wait_terminal_async(api, job)
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
            assert final["artifact_ids"] == []
            assert fence is not None and retired is not None
            assert attempts >= 3
            assert dispatcher._io.pending_cleanup == {fence}
            assert retired.is_dir() and store.reserved_bytes > 0
            assert core.jobs.free_slots("cpu") == ["cpu:1"]

            failed_attempts = attempts
            failing = False
            await dispatcher.tick()
            assert await asyncio.to_thread(entered.wait, 3)
            # The actual filesystem operation is blocked. Another tick and
            # REST reads continue and do not dispatch another attempt.
            await asyncio.wait_for(dispatcher.tick(), 2)
            response = await asyncio.wait_for(
                api.get(f"/v1/jobs/{job}", headers=OPERATOR), 2
            )
            assert response.json()["error"]["code"] == "CLEANUP_UNVERIFIED"
            assert attempts == failed_attempts + 1
            assert retired.is_dir() and store.reserved_bytes > 0
            assert core.jobs.free_slots("cpu") == ["cpu:1"]

            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                resume.set()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert not retired.exists()
                assert not dispatcher._io.pending_cleanup and store.reserved_bytes == 0
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert release_busy.is_set()
                assert dispatcher._gpu_quarantined
                assert dispatcher._quarantined_jobs == {job}
                assert core.jobs.free_slots("cpu") == ["cpu:1"]
                assert attempts == failed_attempts + 1
                writer.rollback()

            await dispatcher.tick()
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
            assert not dispatcher._gpu_quarantined
            assert not dispatcher._quarantined_jobs
            assert not list(store.staging_dir.iterdir()) and not list(store.native_dir.iterdir())
            after = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
            assert after.json()["state"] == "FAILED" and after.json()["artifact_ids"] == []

            following = await _submit_async(api, "ab02-after-recovery")
            await dispatcher.tick()
            result = await _wait_terminal_async(api, following)
            assert result["state"] == "SUCCEEDED" and result["artifact_ids"]
            await asyncio.wait_for(dispatcher.drain(), 5)
        finally:
            failing = False
            resume.set()


async def test_ab02_native_stop_without_evidence_keeps_lease_and_slot(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    lease = None
    attempts = 0
    proof_unavailable = True
    verify = storage._await_native_reap

    def cannot_confirm_stop(path):
        nonlocal attempts
        if path == lease:
            attempts += 1
            if proof_unavailable:
                raise storage.StorageError("CLEANUP_UNVERIFIED", "Fixture stop evidence unavailable")
        return verify(path)

    async def run(plan, _emit):
        nonlocal lease
        lease = store.native_dir / plan.fence
        worker = await _invalid_native_worker(plan.staging)
        await worker.wait()
        raise AssertionError("the invalid frame should fail")

    monkeypatch.setattr(storage, "_await_native_reap", cannot_confirm_stop)
    monkeypatch.setattr(core.adapters["mock"], "run", run)
    async with app.router.lifespan_context(app), _client(app) as api:
        try:
            job = await _submit_async(api, "ab02-unverified-stop")
            await dispatcher.tick()
            final = await _wait_terminal_async(api, job)
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
            assert final["artifact_ids"] == []
            assert lease is not None
            first_attempts = attempts
            reservation = store.reserved_bytes
            for _ in range(3):
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
            assert attempts == first_attempts + 3
            assert reservation > 0 and store.reserved_bytes == reservation
            assert (lease / "accepted").read_bytes() == b"x"
            assert not (store.native_dir / (storage.RETIRED_NATIVE_PREFIX + lease.name)).exists()
            assert dispatcher._io.pending_cleanup == {lease.name}
            assert dispatcher._gpu_quarantined
            assert core.jobs.free_slots("cpu") == ["cpu:1"]

            proof_unavailable = False
            for _ in range(2):
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
            assert not lease.exists() and not list(store.staging_dir.iterdir())
            assert not dispatcher._io.pending_cleanup and store.reserved_bytes == 0
            assert not dispatcher._gpu_quarantined
            assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        finally:
            proof_unavailable = False
