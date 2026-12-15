"""T05: the CPU lane is independent of a held GPU stop and observation.

The re-audit held the managed unit stop inside ``Runtime.cancel`` and observed a
submitted CPU job stay ``QUEUED`` for as long as the stop was held, because one
shared tick awaited the cancellation and ``runtime.status()`` before scheduling
any lane.

These regressions use a fake Runtime whose GPU ``cancel``/``finish`` and
``status`` can be held.  CPU claim, execution, completion and cancellation must
continue while the stop is held, and no GPU work may start again before the
stop is confirmed.
"""

from __future__ import annotations

import asyncio

from studio.contracts.runtime import RuntimeFault
from tests.core.fakes import (
    FakeAdapter,
    FakeClock,
    FakeRuntime,
    build_container,
    model_document,
)

MOCK_MODELS = (
    ("mock-image", "image", "png"),
    ("mock-audio", "audio", "wav"),
    ("mock-voxel", "voxel", "voxel-json"),
)


class MixedAdapter(FakeAdapter):
    """One backend declaring a CPU image/audio model and a GPU voxel model."""

    def describe(self):
        documents = []
        for model_id, modality, format_name in MOCK_MODELS:
            lane = "gpu" if model_id == "mock-voxel" else "cpu"
            documents.append(
                model_document(
                    model_id,
                    modality,
                    [format_name],
                    lane=lane,
                    peak_vram_mib=1024 if lane == "gpu" else None,
                )
            )
        return tuple(documents)


class HeldRuntime(FakeRuntime):
    """A Runtime whose GPU stop and status can be held by the test."""

    def __init__(self) -> None:
        super().__init__()
        self.held_fence: str | None = None
        self.stop_entered = asyncio.Event()
        self.stop_release = asyncio.Event()
        self.hold_status = False
        self.status_entered = asyncio.Event()
        self.status_release = asyncio.Event()
        self.starts = 0
        self.fence_jobs: dict[str, str] = {}

    async def start(self) -> None:
        self.starts += 1
        await super().start()

    async def status(self):
        if self.hold_status:
            self.status_entered.set()
            await self.status_release.wait()
        return await super().status()

    async def execute(self, plan, emit):
        self.fence_jobs[plan.fence] = plan.job_id
        return await super().execute(plan, emit)

    async def cancel(self, fence: str) -> None:
        if fence == self.held_fence:
            self.stop_entered.set()
            await self.stop_release.wait()
        # ``FakeRuntime.cancel`` releases *every* job hold; an unrelated CPU
        # cancel would then let a held GPU job run to completion.  Release only
        # the cancelled fence's own job.
        self.cancel_calls.append(fence)
        event = self.cancel_events.get(fence)
        if event is None:
            event = asyncio.Event()
            self.cancel_events[fence] = event
        event.set()
        job_id = self.fence_jobs.get(fence)
        if job_id is not None:
            self.hold(job_id).set()

    async def finish(self, fence: str, keep_warm: bool) -> None:
        if fence == self.held_fence:
            self.stop_entered.set()
            await self.stop_release.wait()
        await super().finish(fence, keep_warm)


def _submit(container, key: str, model: str) -> str:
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


async def _drive_until(dispatcher, predicate, *, timeout: float = 10.0) -> None:
    """Tick like the production loop; a blocked tick is a failure."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        try:
            await asyncio.wait_for(dispatcher.tick(), timeout=2.0)
        except TimeoutError:  # pragma: no cover - the pre-fix behaviour
            raise AssertionError("a scheduling tick blocked while the GPU stop was held") from None
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached while the GPU stop was held")


async def test_cpu_work_and_cancel_settle_while_a_gpu_stop_is_held(tmp_path) -> None:
    runtime = HeldRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=MixedAdapter(), clock=FakeClock()
    )
    dispatcher = container.dispatcher
    try:
        gpu_job = _submit(container, "held-stop-gpu-01", "mock-voxel")
        runtime.script(gpu_job, hold_at="RUNNING")
        await dispatcher.tick()
        await runtime.wait_paused(gpu_job)

        fence = container.jobs.row(gpu_job)["fence"]
        assert fence
        runtime.held_fence = fence
        principal = container.settings.principal("operator")
        assert container.jobs.request_cancel(principal, gpu_job)["state"] == "CANCELLING"

        # The first tick after the cancel intent must not wait for the stop.
        try:
            await asyncio.wait_for(dispatcher.tick(), timeout=2.0)
        except TimeoutError:  # pragma: no cover - the pre-fix behaviour
            raise AssertionError("the shared tick blocked on the held GPU stop") from None
        await asyncio.wait_for(runtime.stop_entered.wait(), timeout=2.0)
        # A slow GPU observation must not block the CPU lane either.
        runtime.hold_status = True
        await dispatcher.tick()

        cpu_one = _submit(container, "held-stop-cpu-01", "mock-image")
        cpu_two = _submit(container, "held-stop-cpu-02", "mock-audio")
        runtime.script(cpu_two, hold_at="RUNNING")
        gpu_next = _submit(container, "held-stop-gpu-02", "mock-voxel")

        await _drive_until(
            dispatcher,
            lambda: _state(container, cpu_one) == "SUCCEEDED"
            and _state(container, cpu_two) == "RUNNING",
        )
        assert container.jobs.request_cancel(principal, cpu_two)["state"] == "CANCELLING"
        await _drive_until(
            dispatcher,
            lambda: _state(container, cpu_one) == "SUCCEEDED"
            and _state(container, cpu_two) == "CANCELLED",
        )

        # While the stop is held: the GPU job has not settled, the next GPU job
        # has not started, and no second GPU execution happened.
        assert _state(container, gpu_job) == "CANCELLING"
        assert _state(container, gpu_next) == "QUEUED"
        assert runtime.executions.count(gpu_job) == 1
        assert gpu_next not in runtime.executions
        assert runtime.max_active.get("gpu", 0) == 1
        assert runtime.active.get("gpu", 0) == 1
        assert not runtime.stop_release.is_set()
        gpu_task = dispatcher._gpu_task
        assert gpu_task is not None and not gpu_task.done()

        # Release the stop and the slow observation; the held GPU work settles
        # before any new GPU run may start.
        runtime.hold_status = False
        runtime.status_release.set()
        runtime.stop_release.set()
        await dispatcher.drain()
        assert _state(container, gpu_job) == "CANCELLED"
        assert container.jobs.public(gpu_job)["artifact_ids"] == []
        assert gpu_next not in runtime.executions
        # The next scheduling pass admits the queued GPU job.
        await _drive_until(dispatcher, lambda: _state(container, gpu_next) == "SUCCEEDED")
        await dispatcher.drain()
        assert _state(container, gpu_next) == "SUCCEEDED"
        assert container.jobs.public(gpu_next)["artifact_ids"]
        assert runtime.executions.count(gpu_job) == 1
    finally:
        runtime.stop_release.set()
        runtime.status_release.set()
        await dispatcher.close()


async def test_a_held_failing_cpu_stop_does_not_block_the_other_cpu_lane(tmp_path) -> None:
    """A slow, failing CPU stop is contained to its own job, not the shared tick."""

    class FailingCpuStop(HeldRuntime):
        async def finish(self, fence: str, keep_warm: bool) -> None:
            if fence == self.failing_fence:
                self.failing_entered.set()
                await self.failing_release.wait()
                raise RuntimeFault("CLEANUP_UNVERIFIED", "the worker could not be stopped")
            await super().finish(fence, keep_warm)

    runtime = FailingCpuStop()
    runtime.failing_fence = None
    runtime.failing_entered = asyncio.Event()
    runtime.failing_release = asyncio.Event()
    container = build_container(
        tmp_path, runtime=runtime, adapter=MixedAdapter(), clock=FakeClock()
    )
    dispatcher = container.dispatcher
    try:
        stuck = _submit(container, "cpu-stop-fail-01", "mock-image")
        runtime.script(stuck, hold_at="RUNNING")
        await dispatcher.tick()
        await runtime.wait_paused(stuck)
        runtime.failing_fence = container.jobs.row(stuck)["fence"]
        principal = container.settings.principal("operator")
        assert container.jobs.request_cancel(principal, stuck)["state"] == "CANCELLING"

        other = _submit(container, "cpu-stop-fail-02", "mock-audio")
        await _drive_until(
            dispatcher,
            lambda: runtime.failing_entered.is_set()
            and _state(container, other) == "SUCCEEDED",
        )
        # The stuck job is still not settled: its stop is held.
        assert _state(container, stuck) == "CANCELLING"
        runtime.failing_release.set()
        await _drive_until(dispatcher, lambda: _state(container, stuck) == "FAILED")
        assert container.jobs.public(stuck)["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert container.jobs.public(other)["artifact_ids"]
    finally:
        runtime.failing_release.set()
        runtime.stop_release.set()
        runtime.status_release.set()
        await dispatcher.close()
