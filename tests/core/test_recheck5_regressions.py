"""Recheck 210ad7f Core regressions (V01, V04, V05, V07).

Each test reproduces the audit barrier with real SQLite, the real ASGI lifespan
and real ``flock``; nothing here uses CUDA, a model, an existing service or the
network.

* V01: a cancelled ``POST /v1/assets`` thread is tracked by the composition
  root's shared store-I/O tracker, so shutdown keeps the data-root lock until
  the import (and its upload-temp cleanup) really ended.
* V04: a transient ``SQLITE_BUSY`` during GPU recovery keeps the quarantine and
  the held slot pending; the next tick retries and admits the next GPU job.
* V05: the timeout/cancel terminal writes wait in a worker thread, so a held
  SQLite writer does not stall a 20 ms callback or a loopback GET.
* V07: the 1 Hz progress decision samples the monotonic clock inside the write
  transaction, so two ordinary updates after a writer wait persist only once.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from studio.api import fixtures
from studio.app import create_app
from studio.contracts.runtime import Progress
from studio.core.clock import FakeClock
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from tests.core.fakes import FakeAdapter, FakeRuntime, build_container

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
MODEL = {"id": "mock-image", "version": "1"}


@contextmanager
def _app(tmp_path: Path) -> Iterator[tuple[object, Container, FakeRuntime]]:
    """A real ASGI app with fake adapters/runtime and no background loop."""
    runtime = FakeRuntime()
    adapter = FakeAdapter()
    clock = FakeClock()
    with ExitStack() as stack:
        stack.enter_context(
            patch("studio.core.container.build_adapters", lambda _settings: {"mock": adapter})
        )
        stack.enter_context(
            patch("studio.core.container.build_runtime", lambda _settings, _a: runtime)
        )
        stack.enter_context(patch("studio.core.container.SystemClock", lambda: clock))
        stack.enter_context(patch.object(Dispatcher, "start", lambda self: None))
        app = create_app(
            data_dir=tmp_path / "data",
            config_path=tmp_path / "studio.yaml",
            profile="mock",
        )
        yield app, app.state.container, runtime


@asynccontextmanager
async def _client(app) -> Iterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1", trust_env=False
    ) as client:
        yield client


def _submit(container: Container, key: str) -> str:
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}},
        key,
    )
    return job["id"]


def _snapshot(data_dir: Path) -> dict[str, object]:
    """Logical rows plus the file layout of the store."""
    with sqlite3.connect(data_dir / "studio.db") as connection:
        jobs = connection.execute(
            "SELECT id, state, revision, fence FROM jobs ORDER BY id"
        ).fetchall()
        assets = connection.execute("SELECT id FROM assets ORDER BY id").fetchall()
        slots = connection.execute(
            "SELECT slot_id, job_id, fence FROM slots ORDER BY slot_id"
        ).fetchall()
    objects_root = data_dir / "objects"
    objects = sorted(
        (str(path.relative_to(objects_root)), path.stat().st_size)
        for path in objects_root.rglob("*")
        if path.is_file()
    )
    staging_root = data_dir / "staging"
    staging = (
        sorted(path.name for path in staging_root.iterdir()) if staging_root.exists() else []
    )
    return {
        "jobs": jobs,
        "assets": assets,
        "slots": slots,
        "objects": objects,
        "staging": staging,
    }


def _object_directories(data_dir: Path) -> list[str]:
    root = data_dir / "objects"
    return sorted(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_dir()
    )


def _short_busy_timeout(container: Container) -> None:
    """Keep real SQLite locking but bound the wait so a busy tick is quick."""
    real_connect = container.db._connect

    def connect():
        connection = real_connect()
        connection.execute("PRAGMA busy_timeout = 50")
        return connection

    container.db._connect = connect


# -- V01 -------------------------------------------------------------------
def test_dispatcher_and_import_share_the_composition_root_tracker(
    tmp_path: Path,
) -> None:
    with _app(tmp_path) as (_app_instance, container, _runtime):
        assert container.store_io is container.dispatcher._io
        assert container.store_io.inflight == 0


async def test_cancelled_import_holds_the_store_until_the_thread_ends(
    tmp_path: Path,
) -> None:
    """The audit's hand-off barrier for ``POST /v1/assets`` (V01).

    The import thread is stopped just before it creates the ``objects/<xx>``
    directory, the request is cancelled and the lifespan starts closing.  A
    second Container must get ``StoreLocked`` while the thread is held; only
    after it ends may the next owner acquire, and it must observe no further
    store mutation.
    """
    with _app(tmp_path) as (app, container, _runtime):
        entered = threading.Event()
        proceed = threading.Event()
        done = threading.Event()
        observed: dict[str, str] = {}
        real_path = container.objects.object_path
        real_import = container.assets.import_asset_file

        def blocked_path(key):
            path = real_path(key)
            entered.set()
            assert proceed.wait(10)
            return path

        def observed_import(*args):
            try:
                return real_import(*args)
            except Exception as exc:
                observed["error"] = type(exc).__name__
                raise
            finally:
                done.set()

        container.objects.object_path = blocked_path
        container.assets.import_asset_file = observed_import

        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        exiting: asyncio.Task[None] | None = None
        try:
            async with _client(app) as api:
                request = asyncio.create_task(
                    api.post(
                        "/v1/assets",
                        params={"project_id": "demo", "filename": "fixture.png"},
                        headers={
                            **OPERATOR,
                            "Content-Type": "application/octet-stream",
                            "Idempotency-Key": "recheck5-cancelled-upload",
                        },
                        content=fixtures.png_checkerboard(),
                    )
                )
                assert await asyncio.to_thread(entered.wait, 5), (
                    "the import never reached the object-directory barrier"
                )
                request.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await request

            # The import thread is still held; shutdown must keep the lock.
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.3)
            assert not exiting.done(), "shutdown released the store while the import ran"
            assert container._store_lock is not None
            assert container.ownership.owned is True
            contender = Container(container.settings)
            with pytest.raises(StoreLocked):
                contender.acquire_store()

            before_release = _object_directories(container.settings.data_dir)
            proceed.set()
            assert await asyncio.to_thread(done.wait, 5), "the import thread never ended"
            await exiting
            exiting = None
            # The thread resumed while the old owner still held the lock and
            # completed its placement; the hand-off happened only afterwards.
            assert "error" not in observed
            assert len(_object_directories(container.settings.data_dir)) == len(
                before_release
            ) + 1
        finally:
            proceed.set()
            if exiting is not None:
                await exiting
            if container._store_lock is not None:
                await lifespan.__aexit__(None, None, None)

        assert container._store_lock is None
        data_dir = container.settings.data_dir
        after_shutdown = _snapshot(data_dir)
        # The deferred upload-temp cleanup ran before the lock was released.
        incoming = data_dir / "objects" / "incoming"
        assert not incoming.exists() or list(incoming.iterdir()) == []
        # The old thread ended before the hand-off; the next owner sees exactly
        # the state the old owner left and nothing changes afterwards.
        second = Container(container.settings)
        second.start()
        try:
            assert _snapshot(data_dir) == after_shutdown
            await asyncio.sleep(0.1)
            assert _snapshot(data_dir) == after_shutdown
        finally:
            second.close()


# -- V04 -------------------------------------------------------------------
async def test_gpu_recovery_retries_slot_release_after_sqlite_busy(
    tmp_path: Path,
) -> None:
    """A single ``SQLITE_BUSY`` must not leak the quarantined GPU slot (V04)."""
    runtime = FakeRuntime()
    core = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    _short_busy_timeout(core)
    dispatcher = core.dispatcher
    try:
        stuck = _submit(core, "recheck5-gpu-recovery-old")
        pending = _submit(core, "recheck5-gpu-recovery-next")
        claim = core.jobs.claim("gpu", "gpu:0")
        assert claim is not None and claim.job_id == stuck
        core.jobs.fail(
            stuck,
            claim.fence,
            "CLEANUP_UNVERIFIED",
            "Fixture cleanup",
            release_slot=False,
        )
        dispatcher._quarantined_jobs.add(stuck)
        dispatcher._gpu_quarantined = True
        assert (await runtime.status())["state"] == "IDLE"

        with contextlib.closing(sqlite3.connect(core.db.path, timeout=5.0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            await asyncio.wait_for(dispatcher._gpu_tick(), 7)
            # The release lost the writer lock: quarantine and pending set stay.
            assert dispatcher._gpu_quarantined is True
            assert dispatcher._quarantined_jobs == {stuck}
            assert core.jobs.free_slots("gpu") == []
            assert core.jobs.public(pending)["state"] == "QUEUED"
            writer.rollback()

        for _ in range(3):
            await dispatcher.tick()
            await dispatcher.drain()

        assert dispatcher._gpu_quarantined is False
        assert dispatcher._quarantined_jobs == set()
        assert core.jobs.free_slots("gpu") == ["gpu:0"]
        assert core.jobs.public(pending)["state"] == "SUCCEEDED"
        assert runtime.executions == [pending]
    finally:
        await dispatcher.close()
        core.close()


# -- V05 -------------------------------------------------------------------
async def _hold_writer(core: Container) -> tuple[threading.Event, threading.Event, object]:
    """Start a real ``BEGIN IMMEDIATE`` writer and return its controls."""
    locked = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with sqlite3.connect(core.db.path, timeout=5.0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(5.0)
            writer.rollback()

    holder = threading.Thread(target=hold)
    holder.start()
    assert await asyncio.to_thread(locked.wait, 5), "the writer lock was never held"
    return locked, release, holder


async def _assert_expiry_does_not_stall_the_loop(
    app, api, container: Container, job: str, claim, *, cancelled: bool
) -> None:
    _locked, release, holder = await _hold_writer(container)
    timer = threading.Timer(1.5, release.set)
    timer.start()
    loop = asyncio.get_running_loop()
    started = loop.time()
    beats: list[float] = []

    def beat() -> None:
        beats.append(loop.time() - started)

    # Two callbacks inside the ~400 ms writer hold prove the loop kept running.
    loop.call_later(0.02, beat)
    loop.call_later(0.35, beat)
    expiring = asyncio.create_task(container.dispatcher._expire(claim, started=False))
    try:
        await asyncio.sleep(0.01)
        reading = asyncio.create_task(api.get(f"/v1/jobs/{job}", headers=OPERATOR))
        await asyncio.sleep(0.4)
        assert len(beats) == 2, f"the event loop missed a beat: {beats}"
        assert max(beats) < 0.45, f"the event loop was blocked for {max(beats):.3f}s"
        response = await asyncio.wait_for(reading, 2)
        assert response.status_code == 200
        assert not release.is_set(), "the GET only progressed after the writer was released"
        assert not expiring.done(), "the terminal write did not wait for the writer"
    finally:
        release.set()
        timer.cancel()
        await asyncio.gather(expiring, return_exceptions=True)
        await asyncio.to_thread(holder.join, 6)

    document = (await api.get(f"/v1/jobs/{job}", headers=OPERATOR)).json()
    if cancelled:
        assert document["state"] == "CANCELLED"
        assert document["error"] is None
    else:
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "TIMEOUT"
    assert document["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job) == []
    assert [path for path in container.objects.objects_dir.rglob("*") if path.is_file()] == []
    assert set(container.jobs.free_slots("cpu")) == {"cpu:0", "cpu:1"}


async def test_timeout_write_waits_off_the_loop(tmp_path: Path) -> None:
    """V05: a 400 ms writer hold must not delay a 20 ms callback or a GET."""
    with _app(tmp_path) as (app, container, _runtime):
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            async with _client(app) as api:
                response = await api.post(
                    "/v1/jobs",
                    headers={**OPERATOR, "Idempotency-Key": "recheck5-timeout-loop"},
                    json={
                        "project_id": "demo",
                        "model": MODEL,
                        "parameters": {"prompt": "timeout"},
                    },
                )
                assert response.status_code == 202, response.text
                job = response.json()["id"]
                claim = container.jobs.claim("cpu", "cpu:0")
                assert claim is not None and claim.job_id == job
                await _assert_expiry_does_not_stall_the_loop(
                    app, api, container, job, claim, cancelled=False
                )
        finally:
            await lifespan.__aexit__(None, None, None)


async def test_cancel_persisted_before_the_deadline_wins_off_the_loop(
    tmp_path: Path,
) -> None:
    """V05: the cancel ordering is unchanged while the terminal write waits."""
    with _app(tmp_path) as (app, container, _runtime):
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            async with _client(app) as api:
                response = await api.post(
                    "/v1/jobs",
                    headers={**OPERATOR, "Idempotency-Key": "recheck5-cancel-loop"},
                    json={
                        "project_id": "demo",
                        "model": MODEL,
                        "parameters": {"prompt": "cancel"},
                    },
                )
                assert response.status_code == 202, response.text
                job = response.json()["id"]
                claim = container.jobs.claim("cpu", "cpu:0")
                assert claim is not None and claim.job_id == job
                principal = container.settings.principal("operator")
                assert container.jobs.request_cancel(principal, job)["state"] == "CANCELLING"
                await _assert_expiry_does_not_stall_the_loop(
                    app, api, container, job, claim, cancelled=True
                )
        finally:
            await lifespan.__aexit__(None, None, None)


# -- V07 -------------------------------------------------------------------
async def test_progress_after_a_writer_wait_stays_within_1hz(tmp_path: Path) -> None:
    """V07: two ordinary updates after a writer wait persist only once."""
    clock = FakeClock()
    core = build_container(tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock)
    holder: threading.Thread | None = None
    release = threading.Event()
    try:
        job = _submit(core, "recheck5-progress-wait")
        claim = core.jobs.claim("cpu", "cpu:0")
        assert claim is not None and claim.job_id == job
        assert core.jobs.record_progress(
            job, claim.fence, Progress("LOADING", "loading", None)
        )
        assert core.jobs.public(job)["state"] == "LOADING"
        clock.advance(2)

        sampled = threading.Event()
        original = clock.monotonic

        def observing_monotonic() -> float:
            value = original()
            sampled.set()
            return value

        clock.monotonic = observing_monotonic

        locked = threading.Event()

        def hold() -> None:
            with sqlite3.connect(core.db.path, timeout=5.0) as writer:
                writer.execute("BEGIN IMMEDIATE")
                locked.set()
                release.wait(5.0)
                writer.rollback()

        holder = threading.Thread(target=hold)
        holder.start()
        assert await asyncio.to_thread(locked.wait, 5)
        before = core.jobs.public(job)["revision"]

        first = asyncio.create_task(
            asyncio.to_thread(
                core.jobs.record_progress,
                job,
                claim.fence,
                Progress("LOADING", "one", 10.0),
            )
        )
        # On the old implementation the clock is sampled here, before the
        # writer wait; the fix samples only after the writer lock is held.
        await asyncio.to_thread(sampled.wait, 1.0)
        clock.advance(2)
        release.set()

        assert await first is True
        assert (
            core.jobs.record_progress(
                job, claim.fence, Progress("LOADING", "two", 20.0)
            )
            is False
        ), "two ordinary updates persisted after the writer wait"
        assert core.jobs.public(job)["revision"] == before + 1

        # State transitions stay immediate in the same tick.
        assert core.jobs.record_progress(
            job, claim.fence, Progress("RUNNING", "run", 30.0)
        )
        assert core.jobs.public(job)["state"] == "RUNNING"
        assert not core.jobs.record_progress(
            job, claim.fence, Progress("RUNNING", "run", 40.0)
        )
    finally:
        release.set()
        if holder is not None:
            await asyncio.to_thread(holder.join, 6)
        await core.dispatcher.close()
        core.close()
