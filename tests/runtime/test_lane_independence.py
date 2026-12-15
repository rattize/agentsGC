"""T05: a GPU stop or observation never blocks the independent CPU lanes.

The regression holds the managed unit's ``stop`` (so ``_gpu_lock`` is held for
the whole stop) and then runs CPU work: ``execute``, ``finish`` and ``cancel``
must all settle before the stop is released.  The same test also proves the
opposite direction of the GPU contract: no new GPU worker is started until the
stop has been confirmed.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path

import pytest

from studio.contracts.runtime import Progress, RuntimeFault
from studio.runtime.fake import FakeAdapter
from tests.runtime.conftest import fake_plan, make_harness, noop_emit, wait_until


class CpuAdapter(FakeAdapter):
    """A second adapter that advertises a CPU-lane model.

    ``RuntimeService`` binds every adapter that advertises nothing (or a GPU
    document) to the managed unit, so the CPU adapter has to declare its lane.
    """

    def describe(self) -> tuple[dict[str, object], ...]:
        return ({"id": "cpu-model", "resources": {"lane": "cpu"}},)


def _gpu_plan(fence: str, job_id: str = "00000000-0000-4000-8000-0000000000a1"):
    return fake_plan(fence=fence, job_id=job_id, lane="gpu", backend_id="mock")


def _cpu_plan(fence: str, job_id: str = "00000000-0000-4000-8000-0000000000c1"):
    return fake_plan(
        fence=fence,
        job_id=job_id,
        lane="cpu",
        backend_id="cpu-mock",
        reuse_key="mock:audio:1:fp32",
        peak_vram_mib=None,
    )


async def test_cpu_work_completes_while_a_gpu_stop_is_held(tmp_path: Path) -> None:
    gpu = FakeAdapter("mock")
    cpu = CpuAdapter("cpu-mock")
    harness = await make_harness(
        tmp_path, adapters={"mock": gpu, "cpu-mock": cpu}
    ).start()
    stop_gate = threading.Event()
    gpu_task: asyncio.Task | None = None
    cancel_task: asyncio.Task | None = None
    second_gpu: asyncio.Task | None = None
    try:
        # One GPU job is running (its adapter call is held) and is then cancelled;
        # the managed unit's stop blocks, so ``_gpu_lock`` stays held.
        gpu.run_gate = asyncio.Event()
        gpu_plan = _gpu_plan("fence-gpu-stop")
        gpu_task = asyncio.create_task(harness.runtime.execute(gpu_plan, noop_emit))
        await wait_until(lambda: bool(gpu.run_calls))

        harness.unit.stop_gate = stop_gate
        cancel_task = asyncio.create_task(harness.runtime.cancel(gpu_plan.fence))
        await wait_until(lambda: len(harness.unit.stop_calls) == 1)
        assert harness.runtime._gpu_lock.locked() is True
        assert cancel_task.done() is False

        # -- a CPU job executes and finishes while the GPU stop is held
        cpu_plan = _cpu_plan("fence-cpu-finish")
        result = await asyncio.wait_for(
            harness.runtime.execute(cpu_plan, noop_emit), timeout=2.0
        )
        assert result.artifacts == ()
        await asyncio.wait_for(
            harness.runtime.finish(cpu_plan.fence, keep_warm=False), timeout=2.0
        )
        assert harness.runtime._fences.get(cpu_plan.fence).phase == "FINISHED"
        assert harness.runtime._fences.get(cpu_plan.fence).lane == "cpu"
        assert harness.runtime._gpu_lock.locked() is True
        assert cancel_task.done() is False

        # -- a CPU cancellation settles while the GPU stop is held
        cpu.run_gate = asyncio.Event()
        cancel_plan = _cpu_plan(
            "fence-cpu-cancel", job_id="00000000-0000-4000-8000-0000000000c2"
        )
        cpu_task = asyncio.create_task(harness.runtime.execute(cancel_plan, noop_emit))
        await wait_until(lambda: len(cpu.run_calls) == 2)
        await asyncio.wait_for(harness.runtime.cancel(cancel_plan.fence), timeout=2.0)
        with pytest.raises(RuntimeFault) as excinfo:
            await asyncio.wait_for(cpu_task, timeout=2.0)
        assert excinfo.value.code == "CANCELLED"
        assert cpu.cancel_calls == [cancel_plan.fence]
        assert harness.runtime._fences.get(cancel_plan.fence).phase == "CANCELLED"
        assert harness.runtime._gpu_lock.locked() is True
        assert cancel_task.done() is False
        cpu.run_gate = None

        # -- no GPU worker is started before the stop is confirmed
        assert harness.unit.start_calls == 1
        second_gpu = asyncio.create_task(
            harness.runtime.execute(
                _gpu_plan("fence-gpu-after", "00000000-0000-4000-8000-0000000000a2"),
                noop_emit,
            )
        )
        await asyncio.sleep(0.05)
        assert second_gpu.done() is False
        assert harness.unit.start_calls == 1

        # -- once the stop is confirmed the cancellation settles and the GPU may
        #    start again
        stop_gate.set()
        await asyncio.wait_for(cancel_task, timeout=2.0)
        with pytest.raises(RuntimeFault) as cancelled:
            await asyncio.wait_for(gpu_task, timeout=2.0)
        assert cancelled.value.code == "CANCELLED"
        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]

        gpu.run_gate.set()
        await asyncio.wait_for(second_gpu, timeout=2.0)
        assert harness.unit.start_calls == 2
    finally:
        stop_gate.set()
        if gpu.run_gate is not None:
            gpu.run_gate.set()
        for task in (cancel_task, second_gpu, gpu_task):
            if task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(task, timeout=2.0)
        await harness.runtime.close()


async def test_cpu_work_completes_while_a_gpu_status_observation_is_held(
    tmp_path: Path,
) -> None:
    gpu = FakeAdapter("mock")
    cpu = CpuAdapter("cpu-mock")
    harness = await make_harness(
        tmp_path, adapters={"mock": gpu, "cpu-mock": cpu}
    ).start()
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = harness.runtime._observe

    async def blocked_observe():  # noqa: ANN202 - test seam
        entered.set()
        await gate.wait()
        return await original()

    setattr(harness.runtime, "_observe", blocked_observe)
    status_task = asyncio.create_task(harness.runtime.status())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        assert harness.runtime._gpu_lock.locked() is True

        cpu.run_gate = asyncio.Event()
        plan = _cpu_plan("fence-cpu-status")
        cpu_task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(cpu.run_calls))
        await asyncio.wait_for(harness.runtime.cancel(plan.fence), timeout=2.0)
        with pytest.raises(RuntimeFault) as excinfo:
            await asyncio.wait_for(cpu_task, timeout=2.0)
        assert excinfo.value.code == "CANCELLED"
        cpu.run_gate = None

        finish_plan = _cpu_plan(
            "fence-cpu-status-finish", job_id="00000000-0000-4000-8000-0000000000c3"
        )
        await asyncio.wait_for(
            harness.runtime.execute(finish_plan, noop_emit), timeout=2.0
        )
        await asyncio.wait_for(
            harness.runtime.finish(finish_plan.fence, keep_warm=True), timeout=2.0
        )
        assert harness.runtime._fences.get(finish_plan.fence).phase == "FINISHED"
        assert status_task.done() is False
    finally:
        gate.set()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(status_task, timeout=2.0)
        await harness.runtime.close()


async def test_cpu_work_completes_while_a_quarantining_stop_is_held(
    tmp_path: Path,
) -> None:
    """The CPU lanes keep running even when the GPU stop ends in quarantine."""

    gpu = FakeAdapter("mock")
    cpu = CpuAdapter("cpu-mock")
    harness = await make_harness(
        tmp_path, adapters={"mock": gpu, "cpu-mock": cpu}
    ).start()
    stop_gate = threading.Event()
    cancel_task: asyncio.Task | None = None
    gpu_task: asyncio.Task | None = None
    try:
        gpu.run_gate = asyncio.Event()
        gpu_plan = _gpu_plan("fence-gpu-quarantine")
        gpu_task = asyncio.create_task(harness.runtime.execute(gpu_plan, noop_emit))
        await wait_until(lambda: bool(gpu.run_calls))

        harness.unit.stop_gate = stop_gate
        harness.unit.stop_failures = 1
        cancel_task = asyncio.create_task(harness.runtime.cancel(gpu_plan.fence))
        await wait_until(lambda: len(harness.unit.stop_calls) == 1)

        # CPU work settles while the failing stop is still held.
        cpu_plan = _cpu_plan("fence-cpu-quarantine")
        await asyncio.wait_for(
            harness.runtime.execute(cpu_plan, noop_emit), timeout=2.0
        )
        await asyncio.wait_for(
            harness.runtime.finish(cpu_plan.fence, keep_warm=False), timeout=2.0
        )
        assert harness.runtime._fences.get(cpu_plan.fence).phase == "FINISHED"
        assert harness.runtime._gpu_lock.locked() is True

        stop_gate.set()
        with pytest.raises(RuntimeFault) as excinfo:
            await asyncio.wait_for(cancel_task, timeout=2.0)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        with pytest.raises(RuntimeFault):
            await asyncio.wait_for(gpu_task, timeout=2.0)
        assert (await harness.status())["state"] == "QUARANTINED"

        # The GPU never restarts, and CPU work still completes afterwards.
        assert harness.unit.start_calls == 1
        with pytest.raises(RuntimeFault):
            await harness.runtime.execute(
                _gpu_plan("fence-gpu-blocked", "00000000-0000-4000-8000-0000000000a3"),
                noop_emit,
            )
        assert harness.unit.start_calls == 1
        after = _cpu_plan("fence-cpu-after", "00000000-0000-4000-8000-0000000000c4")
        await asyncio.wait_for(harness.runtime.execute(after, noop_emit), timeout=2.0)
        await asyncio.wait_for(
            harness.runtime.finish(after.fence, keep_warm=False), timeout=2.0
        )
        assert harness.runtime._fences.get(after.fence).phase == "FINISHED"
    finally:
        stop_gate.set()
        if gpu.run_gate is not None:
            gpu.run_gate.set()
        for task in (cancel_task, gpu_task):
            if task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(task, timeout=2.0)
        await harness.runtime.close()


async def test_cpu_emit_is_never_serialised_by_the_gpu_lock(tmp_path: Path) -> None:
    """A CPU job's own progress emission must not wait for the GPU lane."""

    gpu = FakeAdapter("mock")
    cpu = CpuAdapter("cpu-mock")
    harness = await make_harness(
        tmp_path, adapters={"mock": gpu, "cpu-mock": cpu}
    ).start()
    seen: list[Progress] = []

    async def emit(progress: Progress) -> None:
        seen.append(progress)

    try:
        gpu.run_gate = asyncio.Event()
        gpu_task = asyncio.create_task(
            harness.runtime.execute(_gpu_plan("fence-gpu-emit"), noop_emit)
        )
        await wait_until(lambda: bool(gpu.run_calls))

        # The GPU lane holds no lock while the adapter runs, so a CPU job that
        # emits progress runs to completion here.
        await asyncio.wait_for(
            harness.runtime.execute(_cpu_plan("fence-cpu-emit"), emit), timeout=2.0
        )
        assert [item.phase for item in seen] == ["RUNNING"]

        gpu.run_gate.set()
        await asyncio.wait_for(gpu_task, timeout=2.0)
    finally:
        if gpu.run_gate is not None:
            gpu.run_gate.set()
        await harness.runtime.close()
