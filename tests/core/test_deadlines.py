"""CS-05: one claim-based deadline governs every stage through publication."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.core.clock import SystemClock
from studio.core.dispatch import Dispatcher
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}


def _submit(container, key: str) -> str:
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}},
        key,
    )
    return job["id"]


def _set_timeout(container, job_id: str, seconds: int) -> None:
    with container.db.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET timeout_seconds = ? WHERE id = ?", (seconds, job_id)
        )


def _slot_owner(container, slot_id: str = "cpu:0"):
    with container.db.connect() as connection:
        return connection.execute(
            "SELECT job_id FROM slots WHERE slot_id = ?", (slot_id,)
        ).fetchone()[0]


def _assert_no_publication(container, job_id: str) -> None:
    assert container.jobs.public(job_id)["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job_id) == []
    assert [p for p in container.objects.objects_dir.rglob("*") if p.is_file()] == []


class AdvanceAt(Dispatcher):
    """Advance a FakeClock at one named barrier."""

    def __init__(self, container, clock: FakeClock, stage: str, seconds: float = 61) -> None:
        super().__init__(container)
        self.clock = clock
        self.stage = stage
        self.seconds = seconds

    async def _after_claim(self, claim) -> None:
        if self.stage == "claim":
            self.clock.advance(self.seconds)

    async def _after_plan(self, claim, plan) -> None:
        if self.stage == "plan":
            self.clock.advance(self.seconds)

    async def _after_admit(self, claim, plan) -> None:
        if self.stage == "admit":
            self.clock.advance(self.seconds)

    async def _after_execute(self, claim, result) -> None:
        if self.stage == "execute":
            self.clock.advance(self.seconds)

    async def _after_placement(self, claim, collected) -> None:
        if self.stage == "placement":
            self.clock.advance(self.seconds)

    async def _before_commit(self, job_id: str, fence: str) -> None:
        if self.stage == "cas":
            self.clock.advance(self.seconds)


async def _run_stage(tmp_path, stage: str, *, lane: str = "cpu"):
    clock = FakeClock()
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane=lane), clock=clock
    )
    job = _submit(container, f"deadline-{stage}-01")
    dispatcher = AdvanceAt(container, clock, stage)
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "TIMEOUT"
    if stage in ("claim", "plan", "admit"):
        assert runtime.executions == []
    else:
        assert runtime.executions
    _assert_no_publication(container, job)
    assert _slot_owner(container) is None
    await dispatcher.close()
    return container, runtime


async def test_deadline_at_claim_expires_before_preparation(tmp_path) -> None:
    await _run_stage(tmp_path, "claim")


async def test_deadline_after_preparation_before_admission(tmp_path) -> None:
    _container, runtime = await _run_stage(tmp_path, "plan", lane="gpu")
    assert runtime.admit_calls == []


async def test_deadline_after_admission_before_execution(tmp_path) -> None:
    _container, runtime = await _run_stage(tmp_path, "admit", lane="gpu")
    assert runtime.admit_calls  # admission happened, inference did not
    assert runtime.executions == []


async def test_deadline_after_execute_discards_result(tmp_path) -> None:
    _container, runtime = await _run_stage(tmp_path, "execute")
    assert runtime.executions  # inference ran, nothing was published


async def test_deadline_after_placement_discards_files(tmp_path) -> None:
    await _run_stage(tmp_path, "placement")


async def test_deadline_before_success_cas_discards_files(tmp_path) -> None:
    await _run_stage(tmp_path, "cas")


async def test_user_cancel_before_deadline_wins(tmp_path) -> None:
    clock = FakeClock()
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=clock)
    job = _submit(container, "cancel-first-01")
    runtime.script(job, hold_at="RUNNING")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await runtime.wait_paused(job)
    principal = container.settings.principal("operator")
    assert container.jobs.request_cancel(principal, job)["state"] == "CANCELLING"
    clock.advance(61)
    runtime.release(job)
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "CANCELLED"
    assert document["error"] is None
    _assert_no_publication(container, job)
    assert _slot_owner(container) is None
    await dispatcher.close()


async def test_deadline_before_user_cancel_keeps_timeout(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "timeout-first-01")
    _set_timeout(container, job, 1)
    runtime.script(job, delay=2.0)
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "TIMEOUT"
    principal = container.settings.principal("operator")
    after = container.jobs.request_cancel(principal, job)
    assert after["state"] == "FAILED"
    assert after["error"]["code"] == "TIMEOUT"
    _assert_no_publication(container, job)
    assert _slot_owner(container) is None
    await dispatcher.close()


async def test_timeout_cleanup_unverified_keeps_slot_and_quarantines(tmp_path) -> None:
    class UnverifiedFinish(FakeRuntime):
        async def finish(self, fence: str, keep_warm: bool) -> None:
            if not keep_warm:
                raise RuntimeError("stop failed")
            await super().finish(fence, keep_warm)

    runtime = UnverifiedFinish()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    job = _submit(container, "timeout-cleanup-01")
    _set_timeout(container, job, 1)
    runtime.script(job, delay=2.0)
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "CLEANUP_UNVERIFIED"
    assert _slot_owner(container, "gpu:0") == job
    _assert_no_publication(container, job)

    # Runtime reports the quarantine until an operator/recovery pass clears it.
    runtime.status_document["state"] = "QUARANTINED"
    blocked = _submit(container, "timeout-cleanup-02")
    await dispatcher.tick()
    await dispatcher.drain()
    assert container.jobs.public(blocked)["state"] == "QUEUED"
    assert runtime.executions == [job]

    # Runtime proves recovery: the quarantined slot is released and new work runs.
    runtime.status_document["state"] = "IDLE"
    await dispatcher.tick()
    await dispatcher.drain()
    assert _slot_owner(container, "gpu:0") is None
    assert container.jobs.public(blocked)["state"] == "SUCCEEDED"
    await dispatcher.close()


@pytest.mark.parametrize(
    "code",
    [
        "MODEL_UNAVAILABLE",
        "INVALID_INPUT",
        "CONFLICT",
        "TIMEOUT",
        "GPU_OOM",
        "WORKER_CRASH",
        "UPSTREAM_ERROR",
        "UPSTREAM_UNKNOWN",
        "ARTIFACT_INVALID",
        "DISK_FULL",
    ],
)
async def test_public_error_codes_pass_through(tmp_path, code: str) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, f"fault-{code.lower()}-01")
    runtime.script(job, fault=code)
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == code
    _assert_no_publication(container, job)
    await container.dispatcher.close()


async def test_unknown_fault_code_becomes_internal(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "fault-unknown-01")
    runtime.script(job, fault="NOT_A_PUBLIC_CODE")
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    assert container.jobs.public(job)["error"]["code"] == "INTERNAL"
    await container.dispatcher.close()


async def test_cancelled_fault_settles_as_cancelled(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "fault-cancelled-01")
    runtime.script(job, fault="CANCELLED")
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "CANCELLED"
    assert document["error"] is None
    assert _slot_owner(container) is None
    await container.dispatcher.close()


async def test_non_cleanup_fault_does_not_override_cancelling(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "cancel-vs-fault-01")
    claim = container.jobs.claim("cpu", "cpu:0")
    assert claim is not None
    principal = container.settings.principal("operator")
    assert container.jobs.request_cancel(principal, job)["state"] == "CANCELLING"
    # A worker fault that loses the race must not replace the cancel intent.
    await container.dispatcher._fault(
        claim, RuntimeFault("GPU_OOM", "the worker ran out of memory")
    )
    document = container.jobs.public(job)
    assert document["state"] == "CANCELLED"
    assert document["error"] is None
    assert _slot_owner(container) is None
    await container.dispatcher.close()


def _run_with_writer_contention(
    tmp_path,
    *,
    timeout_seconds: int,
    hold_seconds: float,
) -> tuple[object, object, str]:
    """Run one job while a second connection holds SQLite's writer lock."""
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=SystemClock()
    )
    job = _submit(container, f"writer-lock-{timeout_seconds}-{hold_seconds}")
    _set_timeout(container, job, timeout_seconds)

    entered = threading.Event()
    allow_publish = threading.Event()

    class Contended(Dispatcher):
        async def _before_commit(self, job_id: str, fence: str) -> None:
            entered.set()
            await asyncio.to_thread(allow_publish.wait, 5)

    dispatcher = Contended(container)

    def hold_writer() -> None:
        with sqlite3.connect(container.db.path, timeout=5.0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            # Publication starts only once the competing writer owns the lock.
            allow_publish.set()
            time.sleep(hold_seconds)
            writer.rollback()

    async def drive() -> None:
        async def tick_and_drain() -> None:
            await dispatcher.tick()
            await dispatcher.drain()

        task = asyncio.create_task(tick_and_drain())
        assert await asyncio.to_thread(entered.wait, 5)
        holder = threading.Thread(target=hold_writer)
        holder.start()
        await task
        await asyncio.to_thread(holder.join, 5)

    asyncio.run(drive())
    return container, runtime, job


def test_writer_lock_wait_past_the_deadline_cannot_publish(tmp_path) -> None:
    # R05: a 1s job whose success CAS waits 1.25s for BEGIN IMMEDIATE must not
    # still publish after the deadline.
    container, runtime, job = _run_with_writer_contention(
        tmp_path, timeout_seconds=1, hold_seconds=1.25
    )
    try:
        document = container.jobs.public(job)
        assert runtime.executions == [job]  # inference ran; publication did not
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "TIMEOUT"
        _assert_no_publication(container, job)
        assert _slot_owner(container) is None
    finally:
        asyncio.run(container.dispatcher.close())


def test_writer_lock_wait_within_the_deadline_still_publishes(tmp_path) -> None:
    container, runtime, job = _run_with_writer_contention(
        tmp_path, timeout_seconds=30, hold_seconds=0.2
    )
    try:
        document = container.jobs.public(job)
        assert runtime.executions == [job]
        assert document["state"] == "SUCCEEDED"
        assert document["error"] is None
        assert len(document["artifact_ids"]) == 1
        assert [p for p in container.objects.objects_dir.rglob("*") if p.is_file()]
        assert _slot_owner(container) is None
    finally:
        asyncio.run(container.dispatcher.close())


def test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout(tmp_path) -> None:
    # S08: SQLite's busy timeout gives up before the 1s claim expires, so the
    # guard after BEGIN IMMEDIATE never runs.  The wait must be bounded by the
    # remaining claim time and the expiry mapped to the deadline path instead
    # of an ordinary publication failure.
    container, runtime, job = _run_with_writer_contention(
        tmp_path, timeout_seconds=1, hold_seconds=5.4
    )
    try:
        document = container.jobs.public(job)
        assert runtime.executions == [job]  # inference ran; publication did not
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "TIMEOUT"
        _assert_no_publication(container, job)
        assert _slot_owner(container) is None
    finally:
        asyncio.run(container.dispatcher.close())


def test_cancel_persisted_before_the_deadline_wins_over_a_busy_writer(tmp_path) -> None:
    # S08: the deadline path still resolves through cancel ordering.  The user
    # cancel is durable before the writer lock is contended, so the expired
    # busy wait must settle CANCELLED rather than replace the intent.
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=SystemClock()
    )
    job = _submit(container, "busy-writer-cancel-01")
    _set_timeout(container, job, 1)
    entered = threading.Event()
    release = threading.Event()

    class Contended(Dispatcher):
        async def _before_commit(self, job_id: str, fence: str) -> None:
            entered.set()
            await asyncio.to_thread(release.wait, 5)

    dispatcher = Contended(container)
    principal = container.settings.principal("operator")

    def hold_writer() -> None:
        with sqlite3.connect(container.db.path, timeout=5.0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            release.set()
            time.sleep(2.5)
            writer.rollback()

    async def tick_and_drain() -> None:
        await dispatcher.tick()
        await dispatcher.drain()

    async def drive() -> None:
        task = asyncio.create_task(tick_and_drain())
        assert await asyncio.to_thread(entered.wait, 5)
        # The cancel is committed while the publication is still paused.
        assert container.jobs.request_cancel(principal, job)["state"] == "CANCELLING"
        holder = threading.Thread(target=hold_writer)
        holder.start()
        await task
        await asyncio.to_thread(holder.join, 5)

    asyncio.run(drive())
    try:
        document = container.jobs.public(job)
        assert runtime.executions == [job]
        assert document["state"] == "CANCELLED"
        assert document["error"] is None
        _assert_no_publication(container, job)
        assert _slot_owner(container) is None
    finally:
        asyncio.run(container.dispatcher.close())


async def test_collection_does_not_stall_the_event_loop(tmp_path, monkeypatch) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    job = _submit(container, "slow-collect-01")
    beats = {"count": 0, "before": 0, "after": 0}
    original = container.objects.collect

    def slow_collect(*args, **kwargs):
        beats["before"] = beats["count"]
        time.sleep(0.3)
        beats["after"] = beats["count"]
        return original(*args, **kwargs)

    monkeypatch.setattr(container.objects, "collect", slow_collect)
    stop = asyncio.Event()

    async def heartbeat() -> None:
        while not stop.is_set():
            beats["count"] += 1
            await asyncio.sleep(0.01)

    ticker = asyncio.create_task(heartbeat())
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    stop.set()
    await ticker
    assert container.jobs.public(job)["state"] == "SUCCEEDED"
    # The heartbeat kept advancing while collection slept in a worker thread.
    assert beats["after"] - beats["before"] >= 5
    await container.dispatcher.close()


async def test_tick_does_not_block_the_event_loop_on_a_sqlite_writer(
    tmp_path,
) -> None:
    """U06: the wait-deadline write waits off the event loop.

    The re-audit held ``BEGIN IMMEDIATE`` for ~400 ms and a 20 ms event-loop
    callback ran after 431 ms because ``tick`` wrote the deadline expiry
    synchronously.  The write now runs in a worker thread tracked by the
    dispatcher's I/O tracker, so the loop keeps serving callbacks while SQLite
    is contended and the tick still completes after the writer releases.
    """
    core = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    locked = threading.Event()
    release = threading.Event()

    def hold_writer() -> None:
        with sqlite3.connect(core.db.path, timeout=5.0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(2.0)
            writer.rollback()

    holder = threading.Thread(target=hold_writer)
    holder.start()
    tick_task: asyncio.Task[None] | None = None
    try:
        assert await asyncio.to_thread(locked.wait, 5), "the writer lock was never held"
        loop = asyncio.get_running_loop()
        observed: asyncio.Future[float] = loop.create_future()
        started = loop.time()

        def beat() -> None:
            if not observed.done():
                observed.set_result(loop.time() - started)

        loop.call_later(0.02, beat)
        tick_task = asyncio.create_task(core.dispatcher.tick())
        elapsed = await asyncio.wait_for(observed, 6)
        assert elapsed < 0.15, f"the event loop was blocked for {elapsed:.3f}s"
        release.set()
        await tick_task
        tick_task = None
    finally:
        release.set()
        if tick_task is not None:
            await asyncio.gather(tick_task, return_exceptions=True)
        await asyncio.to_thread(holder.join, 6)
        await core.dispatcher.close()
        core.close()


def test_busy_lane_claim_defers_instead_of_aborting_the_deadline_tick(
    tmp_path,
) -> None:
    """U06: a lane claim that loses SQLite's writer lock is retried, not fatal.

    The re-audit's standard run failed at ``_schedule_lane -> jobs.claim`` with
    ``database is locked`` while another lane's publication CAS contended for
    the writer lock.  The claim is now bounded by SQLite's busy timeout and a
    busy error only defers the slot to the next tick; the publication deadline
    still settles FAILED/TIMEOUT with zero assets.
    """
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=SystemClock()
    )
    first = _submit(container, "busy-claim-publication-01")
    _set_timeout(container, first, 1)
    entered = threading.Event()
    allow_publish = threading.Event()
    locked = threading.Event()

    class Contended(Dispatcher):
        async def _before_commit(self, job_id: str, fence: str) -> None:
            entered.set()
            await asyncio.to_thread(allow_publish.wait, 10)

    dispatcher = Contended(container)

    def hold_writer() -> None:
        # Longer than SQLite's 5 s busy timeout: the claim must give up and be
        # retried instead of aborting the tick.
        with sqlite3.connect(container.db.path, timeout=5.0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(5.4)
            writer.rollback()

    async def drive() -> str:
        await dispatcher.tick()
        assert await asyncio.to_thread(entered.wait, 5)
        # A second job is queued for the other CPU slot; its claim contends
        # with the publication CAS for SQLite's writer lock.
        second = _submit(container, "busy-claim-lane-01")
        holder = threading.Thread(target=hold_writer)
        holder.start()
        try:
            assert await asyncio.to_thread(locked.wait, 5)
            allow_publish.set()
            # Must not raise: the busy claim is deferred to the next tick.
            await dispatcher.tick()
            await dispatcher.drain()
        finally:
            allow_publish.set()
            await asyncio.to_thread(holder.join, 10)
        return second

    second = asyncio.run(drive())
    try:
        document = container.jobs.public(first)
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "TIMEOUT"
        assert document["artifact_ids"] == []
        assert container.assets.artifacts_for_job(first) == []
        assert _slot_owner(container, "cpu:0") is None
        # The deferred claim retried on the next pass and the tick finished.
        assert container.jobs.public(second)["state"] != "QUEUED"
    finally:
        asyncio.run(container.dispatcher.close())
