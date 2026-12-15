"""T06: a terminal fence leaves no progress marker behind.

The re-audit observed that a successful publication bypasses the generic
terminal transition (``AssetRepository.publish_success`` writes the job row
itself), so the per-fence normal-progress marker was never cleared and grew
with every completed job.

These regressions use the real ``JobRepository`` and a fake Runtime: the marker
is present while the job runs and absent after success, failure, cancellation
and a requeue cycle.
"""

from __future__ import annotations

from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container


def _submit(container, key: str, model: str = "mock-image") -> str:
    job = container.jobs.submit(
        container.settings.principal("operator"),
        {
            "project_id": "demo",
            "model": {"id": model, "version": "1"},
            "parameters": {"prompt": key},
        },
        key,
    )
    return job["id"]


def _state(container, job_id: str) -> str:
    return container.jobs.public(job_id)["state"]


def _marks(container, job_id: str) -> list[tuple[str, str]]:
    return [key for key in container.jobs._progress_marks if key[0] == job_id]


async def test_successful_publication_clears_the_progress_marker(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    dispatcher = container.dispatcher
    try:
        job = _submit(container, "progress-success-01")
        runtime.script(job, hold_at="RUNNING")
        await dispatcher.tick()
        await runtime.wait_paused(job)
        # The marker exists while the fence is alive: the test is not vacuous.
        assert _marks(container, job), "no progress marker was recorded while running"

        runtime.release(job)
        await dispatcher.drain()
        assert _state(container, job) == "SUCCEEDED"
        assert container.jobs.public(job)["artifact_ids"]
        assert _marks(container, job) == []
        assert container.jobs._progress_marks == {}
    finally:
        await dispatcher.close()


async def test_terminal_outcomes_do_not_accumulate_markers(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    dispatcher = container.dispatcher
    principal = container.settings.principal("operator")
    try:
        succeeded = _submit(container, "progress-mix-success")
        await dispatcher.tick()
        await dispatcher.drain()
        assert _state(container, succeeded) == "SUCCEEDED"

        failed = _submit(container, "progress-mix-fail")
        runtime.script(failed, fault="GPU_OOM")
        await dispatcher.tick()
        await dispatcher.drain()
        assert _state(container, failed) == "FAILED"

        cancelled = _submit(container, "progress-mix-cancel")
        runtime.script(cancelled, hold_at="RUNNING")
        await dispatcher.tick()
        await runtime.wait_paused(cancelled)
        assert container.jobs.request_cancel(principal, cancelled)["state"] == "CANCELLING"
        await dispatcher.tick()
        await dispatcher.drain()
        assert _state(container, cancelled) == "CANCELLED"

        for job in (succeeded, failed, cancelled):
            assert _marks(container, job) == []
        assert container.jobs._progress_marks == {}
    finally:
        await dispatcher.close()


async def test_a_requeued_fence_does_not_retain_a_marker(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    dispatcher = container.dispatcher
    try:
        job = _submit(container, "progress-requeue-01")
        runtime.waits[job] = "gpu_external"
        await dispatcher.tick()
        await dispatcher.drain()
        document = container.jobs.public(job)
        assert document["state"] == "QUEUED"
        assert document["wait_reason"] == "gpu_external"
        assert _marks(container, job) == []

        runtime.waits.pop(job, None)
        await dispatcher.tick()
        await dispatcher.drain()
        assert _state(container, job) == "SUCCEEDED"
        assert _marks(container, job) == []
        assert container.jobs._progress_marks == {}
    finally:
        await dispatcher.close()
