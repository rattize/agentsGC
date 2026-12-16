"""Regressions for the AC01-AC05 remediation and adjacent boundaries.

All tests use disposable stores, isolated processes where a crash is needed,
the loopback ASGI client and the fake/mock Runtime; no real GPU, model weight,
external service or credential is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from studio.runtime.lock import HostLock
from studio.storage import objects as storage
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container
from tests.core.test_dispatch import _submit as _submit_core
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.support import OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    PNG_79,
    _build_app,
    _client,
    _snapshot,
    _submit_async,
    _wait_terminal_async,
)

NATIVE_MARKER_WORKER = """
import sys, time
from pathlib import Path
Path(sys.argv[1]).write_text("started")
time.sleep(30)
"""


async def _upload_png(api, key: str, data: bytes = PNG_79):
    return await api.post(
        "/v1/assets",
        params={"project_id": "demo", "filename": f"{key}.png"},
        headers={
            **OPERATOR,
            "Content-Type": "application/octet-stream",
            "Idempotency-Key": key,
        },
        content=data,
    )


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached before timeout")


# ---------------------------------------------------------------------------
# AC01 — durable pre-launch state and native lease recovery
# ---------------------------------------------------------------------------
PRELAUNCH_BOUNDARIES = (
    "before_spawn",
    "after_spawn",
    "before_permit",
    "after_permit",
)


async def _ac01_owner(root: Path, boundary: str) -> None:
    app = _build_app(root)
    core = app.state.container
    store = core.objects
    marker = root / "worker-started"
    metadata = root / "worker.json"
    script = [sys.executable, "-I", "-c", NATIVE_MARKER_WORKER, str(marker)]

    if boundary in PRELAUNCH_BOUNDARIES:
        async with app.router.lifespan_context(app):
            fence = f"ac01-{boundary}"

            def die() -> None:
                print(boundary, flush=True)
                os.kill(os.getpid(), signal.SIGKILL)

            if boundary == "before_spawn":
                async def blocked_spawn(*_args, **_kwargs):
                    die()

                with patch.object(storage, "_spawn_limited", blocked_spawn):
                    await spawn_worker(store.new_staging(fence), script)
            elif boundary == "after_spawn":
                real_spawn = storage._spawn_limited

                async def spawn_then_die(*args, **kwargs):
                    process = await real_spawn(*args, **kwargs)
                    die()
                    return process

                with patch.object(storage, "_spawn_limited", spawn_then_die):
                    await spawn_worker(store.new_staging(fence), script)
            elif boundary == "before_permit":
                def permit_then_die(_output):
                    die()

                with patch.object(store, "_permit_native_output", permit_then_die):
                    await spawn_worker(store.new_staging(fence), script)
            else:
                real_permit = store._permit_native_output

                def permit_and_die(output):
                    real_permit(output)
                    die()

                with patch.object(store, "_permit_native_output", permit_and_die):
                    await spawn_worker(store.new_staging(fence), script)
        return

    if boundary == "post_grant":
        async def run(plan, emit):
            process = await spawn_worker(plan.staging, script)
            await _wait_until(marker.exists, 5.0)
            metadata.write_text(
                json.dumps({"id": plan.job_id, "fence": plan.fence})
            )
            # Give the worker/supervisor a moment to actually run, then kill
            # Core without any orderly cleanup.
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGKILL)
            await process.wait()

        core.adapters["mock"].run = run
        async with app.router.lifespan_context(app), _client(app) as api:
            await _submit_async(api, "ac01-post-grant")
            await asyncio.Event().wait()
        return
    raise AssertionError(f"unknown boundary {boundary}")


@pytest.mark.parametrize("boundary", PRELAUNCH_BOUNDARIES)
async def test_ac01_prelaunch_sigkill_recovers_without_worker(
    tmp_path, monkeypatch, boundary
):
    result = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        __name__,
        "owner",
        str(tmp_path),
        boundary,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(result.communicate(), 20)
    assert result.returncode == -signal.SIGKILL, (stdout, stderr)
    assert stdout.decode().strip() == boundary, stderr.decode()
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 2.0)

    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    async with app.router.lifespan_context(app), _client(app) as api:
        assert not (tmp_path / "worker-started").exists()
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        following = await _submit_async(api, f"ac01-follow-{boundary}")
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
    assert not (tmp_path / "worker-started").exists()


async def test_ac01_post_grant_sigkill_is_interrupted_and_next_job_succeeds(
    tmp_path, monkeypatch
):
    result = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        __name__,
        "owner",
        str(tmp_path),
        "post_grant",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(result.communicate(), 20)
    assert result.returncode == -signal.SIGKILL, (stdout, stderr)
    saved = json.loads((tmp_path / "worker.json").read_text())
    assert (tmp_path / "worker-started").exists()
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 5.0)

    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    async with app.router.lifespan_context(app), _client(app) as api:
        document = await api.get(f"/v1/jobs/{saved['id']}", headers=OPERATOR)
        assert document.status_code == 200
        body = document.json()
        assert body["state"] == "INTERRUPTED"
        assert body["error"]["code"] == "RESTARTED"
        assert body["artifact_ids"] == []
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.capacity_used() == 0
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        following = await _submit_async(api, "ac01-after-worker-crash")
        final = await _wait_terminal_async(api, following)
        assert final["state"] == "SUCCEEDED" and final["artifact_ids"]


async def test_ac01_prepared_only_lease_is_discarded_without_evidence(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    lease = store.native_dir / "ac01-prepared-only"
    lease.mkdir(parents=True)
    (lease / ".prepared").write_bytes(b"prepared\n")
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 0.05)

    async with app.router.lifespan_context(app):
        assert not list(store.native_dir.iterdir())


async def test_ac01_incomplete_new_lease_directory_is_removed_safely(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    incoming = store.native_dir / ".new-crash-fixture"
    incoming.mkdir(parents=True)
    (incoming / ".active").write_bytes(b"")
    (incoming / ".prepared").write_bytes(b"prepared\n")
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 0.05)
    async with app.router.lifespan_context(app):
        assert not list(store.native_dir.iterdir())
        assert store.capacity_used() == 0


@pytest.mark.parametrize(
    "state", ["legacy-active", "permitted-no-evidence", "locked-reaped", "mixed"]
)
async def test_ac01_unverified_lease_still_refuses_startup(
    tmp_path, monkeypatch, state
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    lease = store.native_dir / f"ac01-unverified-{state}"
    lease.mkdir(parents=True)
    holder = None
    lease.joinpath(".active").touch()
    if state == "legacy-active":
        pass
    elif state == "permitted-no-evidence":
        (lease / ".permitted").touch()
    elif state == "locked-reaped":
        (lease / ".permitted").touch()
        holder = os.open(lease / ".reaped", os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)
    else:
        (lease / ".prepared").write_bytes(b"prepared\n")
        (lease / ".permitted").touch()
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 0.05)
    try:
        with pytest.raises(storage.StorageError) as fault:
            async with app.router.lifespan_context(app):
                pytest.fail("an unverified native lease was accepted")
        assert fault.value.code == "CLEANUP_UNVERIFIED"
        assert lease.is_dir()
    finally:
        if holder is not None:
            os.close(holder)


# ---------------------------------------------------------------------------
# AC02 — per-fence CPU/remote slot release independent of GPU/quarantine
# ---------------------------------------------------------------------------
async def test_ac02_degraded_gpu_releases_each_cpu_fence_after_cleanup_and_sqlite(
    tmp_path, monkeypatch
):
    lock_path = tmp_path / "fixture-gpu.lock"
    config = base_config(runtime={"lock_path": str(lock_path)})
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    _short_busy_timeout(core)
    store = core.objects
    remove = storage._force_rmtree
    ordinary_run = core.adapters["mock"].run
    failing_paths: set[Path] = set()
    fences: dict[str, str] = {}
    fail_next = False

    def cleanup(path):
        if path in failing_paths:
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return remove(path)

    async def run(plan, emit):
        nonlocal fail_next
        if not fail_next:
            return await ordinary_run(plan, emit)
        fail_next = False
        retired = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + plan.fence)
        fences[plan.job_id] = plan.fence
        failing_paths.add(retired)
        payload = json.dumps([["accepted", "78"], ["inputs/invalid", "79"]])
        worker = await spawn_worker(
            plan.staging,
            [sys.executable, "-I", "-c", FRAME_WRITER, payload, "0"],
        )
        await worker.wait()
        raise AssertionError("invalid native frame should fail")

    async def fail_job(api, key):
        nonlocal fail_next
        fail_next = True
        job = await _submit_async(api, key)
        await dispatcher.tick()
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert final["artifact_ids"] == []
        await asyncio.wait_for(dispatcher.drain(), 5)
        return job

    with (
        HostLock(lock_path),
        patch.object(core.adapters["mock"], "run", run),
        patch.object(storage, "_force_rmtree", cleanup),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            assert core.runtime_degraded and core.runtime_error == "CONFLICT"
            first = await fail_job(api, "ac02-first")
            second = await fail_job(api, "ac02-second")
            snapshot = _snapshot(tmp_path / "data")
            owners = {slot: owner for slot, owner, _ in snapshot["slots"]}
            assert owners["cpu:0"] == first and owners["cpu:1"] == second
            assert core.jobs.free_slots("cpu") == []
            assert dispatcher._gpu_quarantined is True
            assert dispatcher._io.pending_cleanup == {fences[first], fences[second]}

            # Recover only the second fence: its slot must be released while
            # the first fence remains pending and the GPU stays degraded.
            failing_paths.discard(
                store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fences[second])
            )
            await dispatcher.tick()
            await asyncio.wait_for(dispatcher.drain(), 5)
            await dispatcher.tick()
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert dispatcher._io.pending_cleanup == {fences[first]}
            assert core.jobs.free_slots("cpu") == ["cpu:1"]
            snapshot = _snapshot(tmp_path / "data")
            remaining = {slot: owner for slot, owner, _ in snapshot["slots"] if owner}
            assert remaining == {"cpu:0": first}
            assert dispatcher._gpu_quarantined is True

            # Recover the first fence while a SQLite writer is held: cleanup
            # completes, but the slot cannot be released until the commit can
            # succeed after the writer yields.
            failing_paths.discard(
                store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fences[first])
            )
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
                assert not dispatcher._io.pending_cleanup
                assert not list(store.native_dir.iterdir()) and not list(store.staging_dir.iterdir())
                assert store.reserved_bytes == 0
                assert core.jobs.free_slots("cpu") == ["cpu:1"]
                writer.rollback()
            await dispatcher.tick()
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
            assert not dispatcher._quarantined_jobs
            following = await _submit_async(api, "ac02-after-recovery")
            await dispatcher.tick()
            final = await _wait_terminal_async(api, following)
            assert final["state"] == "SUCCEEDED" and final["artifact_ids"]


async def test_ac02_gpu_slot_remains_quarantined_independently(tmp_path):
    runtime = FakeRuntime()
    core = build_container(
        tmp_path,
        runtime=runtime,
        adapter=FakeAdapter(lane="gpu"),
        clock=FakeClock(),
    )
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    try:
        stuck = _submit_core(core, "ac02-gpu-stuck")
        pending = _submit_core(core, "ac02-gpu-pending")
        claim = core.jobs.claim("gpu", "gpu:0")
        assert claim is not None and claim.job_id == stuck
        assert core.jobs.fail(
            stuck,
            claim.fence,
            "CLEANUP_UNVERIFIED",
            "Fixture cleanup",
            release_slot=False,
        )
        dispatcher._quarantined_jobs.add(stuck)
        dispatcher._gpu_quarantined = True
        runtime.status_document["state"] = "QUARANTINED"
        await dispatcher.tick()
        await dispatcher.drain()
        assert dispatcher._gpu_quarantined is True
        assert dispatcher._quarantined_jobs == {stuck}
        assert core.jobs.free_slots("gpu") == []
        assert core.jobs.public(pending)["state"] == "QUEUED"

        runtime.status_document["state"] = "IDLE"
        await dispatcher.tick()
        await dispatcher.drain()
        assert dispatcher._gpu_quarantined is False
        assert not dispatcher._quarantined_jobs
        assert core.jobs.free_slots("gpu") == ["gpu:0"]
        assert core.jobs.public(pending)["state"] == "SUCCEEDED"
    finally:
        await dispatcher.close()
        core.close()


# ---------------------------------------------------------------------------
# AC03 — upload I/O and cleanup off-loop, ordered and tracked
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("stage", ["write", "fsync", "cleanup"])
async def test_ac03_upload_stages_off_loop_keep_get_and_tick_responsive(
    tmp_path, monkeypatch, stage
):
    config = base_config(limits={"store_bytes": 3 * len(PNG_79) + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    entered, release = threading.Event(), threading.Event()
    real_write, real_fsync, real_unlink = os.write, os.fsync, os.unlink

    async with app.router.lifespan_context(app), _client(app) as api:
        existing = await _upload_png(api, "ac03-existing")
        assert existing.status_code == 201, existing.text
        asset_id = existing.json()["id"]

        def hold_write(fd, data):
            try:
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                path = None
            if path is not None and path.parent == store.incoming_dir:
                entered.set()
                assert release.wait(10)
            return real_write(fd, data)

        def hold_fsync(fd):
            try:
                path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            except OSError:
                path = None
            if path is not None and path.parent == store.incoming_dir:
                entered.set()
                assert release.wait(10)
            return real_fsync(fd)

        def hold_unlink(path, *, dir_fd=None):
            if Path(path).parent == store.incoming_dir:
                entered.set()
                assert release.wait(10)
            return real_unlink(path, dir_fd=dir_fd)

        if stage == "write":
            monkeypatch.setattr(os, "write", hold_write)
        elif stage == "fsync":
            monkeypatch.setattr(os, "fsync", hold_fsync)
        else:
            monkeypatch.setattr(os, "unlink", hold_unlink)

        peak = {"value": 0}
        stop = threading.Event()

        def sample():
            while not stop.is_set():
                peak["value"] = max(peak["value"], store.capacity_used())
                time.sleep(0.001)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        upload = asyncio.create_task(_upload_png(api, f"ac03-blocked-{stage}"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            content = await asyncio.wait_for(
                api.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR), 2
            )
            assert content.status_code == 200 and content.content == PNG_79
            await asyncio.wait_for(core.dispatcher.tick(), 2)
            await asyncio.wait_for(core.dispatcher.drain(), 2)
            assert not upload.done() or stage == "cleanup"
        finally:
            release.set()
            sampler.join(timeout=5)
            stop.set()
            response = await asyncio.wait_for(upload, 10)
        assert response.status_code == 201, response.text
        assert peak["value"] <= 3 * len(PNG_79)
        assert store.capacity_used() == 2 * len(PNG_79)
        assert not list(store.incoming_dir.iterdir())


async def test_ac03_write_fsync_cleanup_order_and_disconnect_handoff(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    events: list[tuple[str, int]] = []
    lock = threading.Lock()
    original_write, original_fsync, original_unlink = os.write, os.fsync, os.unlink
    real_write, real_fsync, real_unlink = original_write, original_fsync, original_unlink

    def record(name: str, size: int = 0) -> None:
        with lock:
            events.append((name, size))

    def observed_write(fd, data):
        try:
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            path = None
        if path is not None and path.parent == store.incoming_dir:
            record("write", len(data))
        return real_write(fd, data)

    def observed_fsync(fd):
        try:
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            path = None
        if path is not None and path.parent == store.incoming_dir:
            record("fsync")
        return real_fsync(fd)

    def observed_unlink(path, *, dir_fd=None):
        if Path(path).parent == store.incoming_dir:
            record("unlink")
        return real_unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "write", observed_write)
        monkeypatch.setattr(os, "fsync", observed_fsync)
        monkeypatch.setattr(os, "unlink", observed_unlink)
        response = await _upload_png(api, "ac03-order")
        assert response.status_code == 201, response.text
        names = [name for name, _ in events]
        assert "write" in names and names.count("write") >= 1
        assert names.index("fsync") > max(i for i, n in enumerate(names) if n == "write")
        assert names.index("unlink") > names.index("fsync")
        assert sum(size for name, size in events if name == "write") == len(PNG_79)
        assert store.usage() == len(PNG_79) and store.reserved_bytes == 0

    # Disconnect while a worker is blocked in write: the cancelled request
    # completes, shutdown keeps the root until the real worker ends, and no
    # old write happens after the next owner acquires the root.
    app = _build_app(tmp_path / "handoff")
    old = app.state.container
    old.dispatcher.tick_seconds = 60
    store = old.objects
    entered, release = threading.Event(), threading.Event()

    def block_write(fd, data):
        try:
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            path = None
        if path is not None and path.parent == store.incoming_dir:
            entered.set()
            assert release.wait(10)
        return original_write(fd, data)

    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting = None
    try:
        async with _client(app) as api:
            monkeypatch.setattr(os, "write", block_write)
            request = asyncio.create_task(_upload_png(api, "ac03-disconnect"))
            assert await asyncio.to_thread(entered.wait, 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 2)
            assert old.store_io.has_inflight(
                next(key for key in old.store_io._inflight if key.startswith("assets:import:"))
            )
            monkeypatch.setattr(os, "write", original_write)
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.2)
            assert not exiting.done()
            successor = Container(old.settings)
            with pytest.raises(StoreLocked):
                successor.acquire_store()
            before = _snapshot(old.settings.data_dir)
            release.set()
            await asyncio.wait_for(exiting, 10)
            exiting = None
            after = _snapshot(old.settings.data_dir)
            assert after["assets"] == before["assets"] == []
            assert not list(store.incoming_dir.iterdir())
            successor.acquire_store()
            try:
                assert _snapshot(old.settings.data_dir) == after
                await asyncio.sleep(0.1)
                assert _snapshot(old.settings.data_dir) == after
            finally:
                successor.release_store()
    finally:
        release.set()
        if exiting is not None:
            await asyncio.gather(exiting, return_exceptions=True)
        if old._store_lock is not None:
            await lifespan.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# AC04 — unlink failures are retained per operation and retried
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("failures", [1, 2])
async def test_ac04_unlink_failures_are_retried_on_the_same_core(
    tmp_path, monkeypatch, failures
):
    cap = 4 * len(PNG_79) + 1
    config = base_config(limits={"store_bytes": cap, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    real_unlink = os.unlink
    target: dict[str, object] = {"path": None, "remaining": failures}

    def fail_unlink(path, *, dir_fd=None):
        candidate = Path(path)
        if candidate.parent == store.incoming_dir:
            if target["path"] is None:
                target["path"] = candidate
            if candidate == target["path"] and target["remaining"] > 0:
                target["remaining"] -= 1
                raise OSError(errno.EIO, "fixture incoming unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "unlink", fail_unlink)
        first = await _upload_png(api, f"ac04-first-{failures}")
        assert first.status_code == 201, first.text
        asset = await api.get(first.headers["Location"], headers=OPERATOR)
        assert asset.status_code == 200
        assert target["remaining"] == failures - 1
        assert dispatcher_pending(core) == 1
        retained = list(store.incoming_dir.iterdir())
        assert len(retained) == 1
        assert store.usage() == 2 * len(PNG_79)
        early_replay = await _upload_png(api, f"ac04-first-{failures}")
        assert early_replay.status_code == 201, early_replay.text
        assert early_replay.json()["id"] == first.json()["id"]
        assert dispatcher_pending(core) == 1
        assert list(store.incoming_dir.iterdir()) == retained

        # A different operation's temp is independent of this pending one.
        other = await _upload_png(api, f"ac04-other-{failures}")
        assert other.status_code == 201, other.text
        assert list(store.incoming_dir.iterdir()) == retained

        for _ in range(failures - 1):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
            assert list(store.incoming_dir.iterdir()) == retained
        for _ in range(2):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not list(store.incoming_dir.iterdir())
        assert not dispatcher_pending(core)
        assert store.reserved_bytes == 0
        assert store.usage() == 2 * len(PNG_79)
        replay = await _upload_png(api, f"ac04-first-{failures}")
        assert replay.status_code == 201
        assert replay.json()["id"] == first.json()["id"]
        third = await _upload_png(api, f"ac04-third-{failures}")
        assert third.status_code == 201, third.text
        assert store.usage() == 3 * len(PNG_79)
        assert len(list(store.incoming_dir.iterdir())) == 0


def dispatcher_pending(core) -> int:
    return len(core.dispatcher._io.pending_cleanup)


async def test_ac04_persistent_unlink_failure_stays_pending_until_resolved(
    tmp_path, monkeypatch
):
    config = base_config(limits={"store_bytes": 3 * len(PNG_79) + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    core.dispatcher.tick_seconds = 60
    store = core.objects
    real_unlink = os.unlink
    failing = {"value": True, "path": None}

    def fail_unlink(path, *, dir_fd=None):
        candidate = Path(path)
        if failing["value"] and candidate.parent == store.incoming_dir:
            if failing["path"] is None:
                failing["path"] = candidate
            if candidate == failing["path"]:
                raise OSError(errno.EIO, "persistent fixture unlink failure")
        return real_unlink(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app), _client(app) as api:
        monkeypatch.setattr(os, "unlink", fail_unlink)
        first = await _upload_png(api, "ac04-persistent")
        assert first.status_code == 201, first.text
        assert first.headers["Location"]
        for _ in range(3):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        retained = list(store.incoming_dir.iterdir())
        assert len(retained) == 1 and dispatcher_pending(core) == 1
        assert store.usage() == 2 * len(PNG_79)
        # Capacity is still charged while the temp remains: a second upload
        # can receive its temp but cannot publish the placement copy.
        blocked = await _upload_png(api, "ac04-persistent-next")
        assert blocked.status_code == 503
        assert blocked.json()["code"] == "DISK_FULL"
        assert set(store.incoming_dir.iterdir()) == set(retained)
        failing["value"] = False
        for _ in range(2):
            await core.dispatcher.tick()
            await asyncio.wait_for(core.dispatcher.drain(), 5)
        assert not list(store.incoming_dir.iterdir()) and dispatcher_pending(core) == 0
        assert store.usage() == len(PNG_79) and store.reserved_bytes == 0
        following = await _upload_png(api, "ac04-persistent-after")
        assert following.status_code == 201, following.text
        assert store.usage() == 2 * len(PNG_79)


# ---------------------------------------------------------------------------
# AC05 — per-slot preparation and stale-fence protection
# ---------------------------------------------------------------------------
async def test_ac05_blocked_preparation_does_not_serialize_other_cpu_slot(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    entered, release = threading.Event(), threading.Event()
    held: dict[str, str] = {}
    original_plan = core.jobs.build_plan

    def hold_first_plan(claim):
        if claim.job_id == held.get("id"):
            entered.set()
            assert release.wait(10)
        return original_plan(claim)

    monkeypatch.setattr(core.jobs, "build_plan", hold_first_plan)
    async with app.router.lifespan_context(app), _client(app) as api:
        first = await _submit_async(api, "ac05-first")
        held["id"] = first
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            second = await _submit_async(api, "ac05-second")
            final = await _wait_terminal_async(api, second, timeout=5)
            assert final["state"] == "SUCCEEDED" and final["artifact_ids"]
            first_doc = await api.get(f"/v1/jobs/{first}", headers=OPERATOR)
            assert first_doc.json()["state"] == "PREPARING"
            assert core.jobs.free_slots("cpu") == ["cpu:1"]
        finally:
            release.set()
        after = await _wait_terminal_async(api, first)
        assert after["state"] == "SUCCEEDED" and after["artifact_ids"]


async def test_ac05_cancel_during_preparation_never_executes_and_cleans(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    store = core.objects
    entered, release = threading.Event(), threading.Event()
    held: dict[str, str] = {}
    original_plan = core.jobs.build_plan
    executed: list[str] = []
    ordinary_run = core.adapters["mock"].run

    def hold_plan(claim):
        if claim.job_id == held.get("id"):
            entered.set()
            assert release.wait(10)
        return original_plan(claim)

    async def observe_run(plan, emit):
        executed.append(plan.job_id)
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(core.jobs, "build_plan", hold_plan)
    monkeypatch.setattr(core.adapters["mock"], "run", observe_run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ac05-cancel-prep")
        held["id"] = job
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            cancel = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert cancel.status_code == 200, cancel.text
            await asyncio.sleep(0.1)
            assert executed == []
            current = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
            assert current.json()["state"] in ("CANCELLING", "CANCELLED")
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
        assert executed == []
        await _wait_until(
            lambda: not list(store.staging_dir.iterdir())
            and not list(store.native_dir.iterdir())
            and core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"],
            timeout=5,
        )
        assert store.capacity_used() == 0 and store.reserved_bytes == 0
        following = await _submit_async(api, "ac05-after-cancel-prep")
        after = await _wait_terminal_async(api, following)
        assert after["state"] == "SUCCEEDED" and after["artifact_ids"]


@pytest.mark.parametrize("phase", ["claim", "plan"])
async def test_ac05_cancel_at_preparation_barriers_never_executes(
    tmp_path, monkeypatch, phase
):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    store = core.objects
    entered, release = asyncio.Event(), asyncio.Event()
    executed: list[str] = []
    ordinary_run = core.adapters["mock"].run

    async def hold_after_claim(claim):
        if phase == "claim":
            entered.set()
            await release.wait()

    async def hold_after_plan(claim, plan):
        if phase == "plan":
            entered.set()
            await release.wait()

    async def observe_run(plan, emit):
        executed.append(plan.job_id)
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(core.dispatcher, "_after_claim", hold_after_claim)
    monkeypatch.setattr(core.dispatcher, "_after_plan", hold_after_plan)
    monkeypatch.setattr(core.adapters["mock"], "run", observe_run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, f"ac05-cancel-at-{phase}")
        try:
            await asyncio.wait_for(entered.wait(), 2)
            cancel = await api.post(f"/v1/jobs/{job}/cancel", headers=OPERATOR)
            assert cancel.status_code == 200, cancel.text
            await asyncio.sleep(0.05)
            assert executed == []
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == [] and executed == []
        await _wait_until(
            lambda: not list(store.staging_dir.iterdir())
            and not list(store.native_dir.iterdir())
            and core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"],
            timeout=5,
        )
        assert store.capacity_used() == 0 and store.reserved_bytes == 0


async def test_ac05_deadline_during_preparation_waits_real_io_then_times_out(
    tmp_path, monkeypatch
):
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    store = core.objects
    entered, release = threading.Event(), threading.Event()
    held: dict[str, str] = {}
    original_plan = core.jobs.build_plan
    executed: list[str] = []
    ordinary_run = core.adapters["mock"].run

    def hold_plan(claim):
        if claim.job_id == held.get("id"):
            entered.set()
            assert release.wait(10)
        return original_plan(claim)

    async def observe_run(plan, emit):
        executed.append(plan.job_id)
        return await ordinary_run(plan, emit)

    monkeypatch.setattr(core.jobs, "build_plan", hold_plan)
    monkeypatch.setattr(core.adapters["mock"], "run", observe_run)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ac05-timeout-prep")
        held["id"] = job
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.sleep(1.25)
            assert executed == []
            current = await api.get(f"/v1/jobs/{job}", headers=OPERATOR)
            assert current.json()["state"] in ("PREPARING", "CANCELLING")
        finally:
            release.set()
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "TIMEOUT"
        assert final["artifact_ids"] == [] and executed == []
        await _wait_until(
            lambda: not list(store.staging_dir.iterdir())
            and core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"],
            timeout=5,
        )
        assert store.capacity_used() == 0 and store.reserved_bytes == 0
        following = await _submit_async(api, "ac05-after-timeout-prep")
        after = await _wait_terminal_async(api, following)
        assert after["state"] == "SUCCEEDED" and after["artifact_ids"]


async def test_ac05_abnormal_preparation_failure_cleans_and_frees_slot(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    core.dispatcher.tick_seconds = 0.02
    store = core.objects
    original_plan = core.jobs.build_plan
    failed = {"triggered": False}

    def broken_plan(claim):
        plan = original_plan(claim)
        if not failed["triggered"]:
            failed["triggered"] = True
            raise RuntimeError("fixture preparation failure")
        return plan

    monkeypatch.setattr(core.jobs, "build_plan", broken_plan)
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await _submit_async(api, "ac05-broken-prep")
        final = await _wait_terminal_async(api, job)
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "INTERNAL"
        assert final["artifact_ids"] == []
        await _wait_until(
            lambda: not list(store.staging_dir.iterdir())
            and core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"],
            timeout=5,
        )
        assert store.capacity_used() == 0 and store.reserved_bytes == 0
        following = await _submit_async(api, "ac05-after-broken-prep")
        after = await _wait_terminal_async(api, following)
        assert after["state"] == "SUCCEEDED" and after["artifact_ids"]


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "owner":
        asyncio.run(_ac01_owner(Path(sys.argv[2]), sys.argv[3]))
