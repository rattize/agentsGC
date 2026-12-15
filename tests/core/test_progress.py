"""T06: the normal-progress limit is per fence, transitions are immediate.

The audit observed four normal progress events with four different stages in a
single clock tick being written (revision +4), and one ``_progress_marks`` entry
retained after a successful publication.  These regressions encode the
corrected behaviour: one accepted normal write per ``(job_id, fence)`` per
second, immediate ``LOADING``/``RUNNING`` transitions, and no marker left by any
terminal path, a requeue or a new claim.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from studio.contracts.runtime import Progress
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}


def _submit(container, key: str) -> str:
    principal = container.settings.principal("operator")
    return container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}},
        key,
    )["id"]


def _claim(container, job: str, lane: str = "cpu", slot: str = "cpu:0"):
    claim = container.jobs.claim(lane, slot)
    assert claim is not None
    assert claim.job_id == job
    return claim


def test_stage_changes_do_not_bypass_the_progress_limit(tmp_path: Path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-stage-01")
    claim = _claim(container, job)
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "running", 10.0)
    )
    revision = container.jobs.public(job)["revision"]

    # One clock tick, four different stage names: the stage is not the key.
    clock.advance(2)
    accepted = [
        container.jobs.record_progress(
            job, claim.fence, Progress("RUNNING", f"phase_{index}", 50.0 + index)
        )
        for index in range(4)
    ]

    assert accepted == [True, False, False, False]
    document = container.jobs.public(job)
    assert document["revision"] == revision + 1
    assert document["progress"] == {"stage": "phase_0", "percent": 50.0}

    # The next interval allows exactly one more normal write.
    clock.advance(1)
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "phase_4", 60.0)
    )
    assert not container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "phase_5", 61.0)
    )
    assert container.jobs.public(job)["revision"] == revision + 2


def test_state_transitions_are_immediate(tmp_path: Path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-transition-01")
    claim = _claim(container, job)
    before = container.jobs.public(job)["revision"]

    # PREPARING -> LOADING -> RUNNING inside one tick: never rate-limited.
    assert container.jobs.record_progress(
        job, claim.fence, Progress("LOADING", "loading", None)
    )
    assert container.jobs.public(job)["state"] == "LOADING"
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "starting", None)
    )
    document = container.jobs.public(job)
    assert document["state"] == "RUNNING"
    # Each transition persists the state and the progress row, so the revision
    # advances by two per transition: both were accepted inside one tick.
    assert document["revision"] == before + 4

    # Ordinary progress in the same tick is still limited.
    assert not container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "generating", 40.0)
    )
    assert container.jobs.public(job)["revision"] == before + 4

    clock.advance(1)
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "generating", 40.0)
    )


def test_stale_fence_progress_is_rejected(tmp_path: Path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-stale-01")
    first = _claim(container, job)
    # A marker that a progress write may have left for this fence.  A requeue is
    # only reachable from PREPARING, so the invariant is exercised directly: the
    # cleared fence must not keep a marker.
    container.jobs._progress_marks[(job, first.fence)] = clock.monotonic()
    assert container.jobs.requeue(job, first.fence, "gpu_offline")
    assert container.jobs._progress_marks == {}

    revision = container.jobs.public(job)["revision"]
    assert not container.jobs.record_progress(
        job, first.fence, Progress("RUNNING", "stale", 20.0)
    )
    assert container.jobs.public(job)["revision"] == revision
    assert container.jobs._progress_marks == {}

    # A new claim under a new fence drops any marker left by the old fence.
    container.jobs._progress_marks[(job, "fence-from-a-previous-claim")] = (
        clock.monotonic()
    )
    second = _claim(container, job)
    assert second.fence != first.fence
    assert container.jobs._progress_marks == {}
    assert container.jobs.record_progress(
        job, second.fence, Progress("RUNNING", "running", 30.0)
    )
    assert not container.jobs.record_progress(
        job, first.fence, Progress("RUNNING", "stale", 40.0)
    )


async def test_success_leaves_no_progress_marker(tmp_path: Path) -> None:
    clock = FakeClock()
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-success-01")
    runtime.script(job, hold_at="RUNNING")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await runtime.wait_paused(job)
    fence = container.jobs.row(job)["fence"]
    assert fence
    runtime.release(job)
    await dispatcher.drain()

    assert container.jobs.public(job)["state"] == "SUCCEEDED"
    assert container.jobs._progress_marks == {}

    # A late emit for the finished fence is refused and leaves nothing behind.
    assert not container.jobs.record_progress(
        job, fence, Progress("RUNNING", "late", 99.0)
    )
    assert container.jobs._progress_marks == {}
    assert container.jobs.clear_progress_marks(job) == 0
    await dispatcher.close()


def test_repeated_terminal_and_requeue_cycles_leave_no_marker(tmp_path: Path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    jobs = container.jobs

    # Requeue twice, then fail: every fence is cleared and refused afterwards.
    job = _submit(container, "progress-requeue-01")
    for _attempt in range(2):
        claim = _claim(container, job)
        jobs._progress_marks[(job, claim.fence)] = clock.monotonic()
        assert jobs.requeue(job, claim.fence, "gpu_offline")
        assert jobs._progress_marks == {}
        assert not jobs.record_progress(
            job, claim.fence, Progress("RUNNING", "stale", 20.0)
        )
        assert jobs._progress_marks == {}
    claim = _claim(container, job)
    assert jobs.record_progress(job, claim.fence, Progress("RUNNING", "running", 10.0))
    assert jobs.fail(job, claim.fence, "INTERNAL", "failed")
    assert jobs._progress_marks == {}
    assert not jobs.record_progress(job, claim.fence, Progress("RUNNING", "late", 30.0))
    assert jobs._progress_marks == {}

    # Timeout and cancel terminals, repeated: the map never grows.
    for attempt in range(2):
        timeout_job = _submit(container, f"progress-timeout-{attempt}")
        claim = _claim(container, timeout_job)
        assert jobs.record_progress(
            timeout_job, claim.fence, Progress("RUNNING", "running", 10.0)
        )
        assert jobs.begin_cancelling(timeout_job, claim.fence)
        assert jobs.fail_timeout(timeout_job, claim.fence)
        assert jobs._progress_marks == {}
        assert not jobs.record_progress(
            timeout_job, claim.fence, Progress("RUNNING", "late", 20.0)
        )
        assert jobs._progress_marks == {}

        cancel_job = _submit(container, f"progress-cancel-{attempt}")
        claim = _claim(container, cancel_job)
        assert jobs.record_progress(
            cancel_job, claim.fence, Progress("RUNNING", "running", 10.0)
        )
        assert jobs.begin_cancelling(cancel_job, claim.fence)
        assert jobs.finish_cancelled(cancel_job, claim.fence)
        assert jobs._progress_marks == {}
        assert not jobs.record_progress(
            cancel_job, claim.fence, Progress("RUNNING", "late", 20.0)
        )
        assert jobs._progress_marks == {}

    # A user cancellation is terminal too, and clears the marker.
    queued_job = _submit(container, "progress-queued-01")
    claim = _claim(container, queued_job)
    assert jobs.record_progress(queued_job, claim.fence, Progress("RUNNING", "r", 10.0))
    assert jobs.finish_cancelled(queued_job, claim.fence) is False
    principal = container.settings.principal("operator")
    assert jobs.request_cancel(principal, queued_job)["state"] == "CANCELLING"
    assert jobs.finish_cancelled(queued_job, claim.fence)
    assert jobs._progress_marks == {}


def test_clear_progress_marks_is_public_and_idempotent(tmp_path: Path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-clear-01")
    claim = _claim(container, job)
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "running", 10.0)
    )

    # The interface the Core uses after a successful publication.
    assert container.jobs.clear_progress_marks(job) == 1
    assert container.jobs.clear_progress_marks(job) == 0
    assert container.jobs._progress_marks == {}
    # Clearing the marker opens the window again immediately.
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "after_clear", 55.0)
    )


def test_concurrent_expiry_never_deletes_a_fresh_marker(tmp_path: Path) -> None:
    """U05: another fence's expiry cannot remove a marker written after it.

    The re-audit paused job B's marker expiry after it had selected job A's old
    marker.  A then recorded a new ordinary progress (the old marker was
    already stale, so its own expiry dropped it), B resumed and deleted A's
    *new* marker, and A's next same-tick update passed (revision +2).

    Marker expiry, the throttle decision, the write and terminal cleanup are
    one critical section: A's fresh write is serialised after B's expiry, so it
    cannot be the marker B removes.  A accepts exactly one normal update in the
    tick and its next same-tick update is refused (revision +1).
    """
    clock = FakeClock()
    core = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    try:
        first = _submit(core, "progress-r4-first")
        second = _submit(core, "progress-r4-second")
        a = _claim(core, first)
        b = _claim(core, second, slot="cpu:1")
        emit = core.jobs.record_progress
        assert emit(first, a.fence, Progress("RUNNING", "start", 1.0))
        before = core.jobs.public(first)["revision"]
        clock.advance(2)

        key = (first, a.fence)
        selected = threading.Event()
        proceed = threading.Event()
        updated = threading.Event()
        accepted: dict[str, bool] = {}
        barrier = threading.local()

        class PauseBeforePop(dict):
            def pop(self, item, default=None):
                if getattr(barrier, "pausing", False) and item == key:
                    selected.set()
                    assert proceed.wait(5)
                return super().pop(item, default)

        core.jobs._progress_marks = PauseBeforePop(core.jobs._progress_marks)

        def expire_from_b() -> bool:
            barrier.pausing = True
            return emit(second, b.fence, Progress("RUNNING", "other-job", 1.0))

        def update_a() -> None:
            accepted["first"] = emit(
                first, a.fence, Progress("RUNNING", "normal-1", 10.0)
            )
            updated.set()

        pending_a = None
        with ThreadPoolExecutor(2) as workers:
            pending_b = workers.submit(expire_from_b)
            try:
                assert selected.wait(3), "the stale marker was never selected"
                pending_a = workers.submit(update_a)
                # B owns the marker critical section: A's fresh write waits for
                # it instead of interleaving with the expiry decision.
                assert not updated.wait(0.2), "the progress write interleaved with expiry"
            finally:
                proceed.set()
            assert pending_b.result(5)
            pending_a.result(5)

        assert accepted["first"] is True
        # The fresh marker is still there and throttles the same tick.
        assert not emit(first, a.fence, Progress("RUNNING", "normal-2", 20.0))
        assert core.jobs.public(first)["revision"] == before + 1
    finally:
        core.close()
