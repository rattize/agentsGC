"""A08/A05: execute, warm reuse, failure teardown and cancellation."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import fake_plan, make_harness, noop_emit, wait_until


def collector() -> tuple[list[object], object]:
    events: list[object] = []

    async def emit(progress) -> None:  # noqa: ANN001 - contract type
        events.append(progress)

    return events, emit


async def test_cold_load_emits_loading_then_running(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        progress, emit = collector()
        result = await harness.runtime.execute(fake_plan(), emit)

        phases = [item.phase for item in progress]
        assert phases[0] == "LOADING"
        assert phases[1] == "RUNNING"
        assert phases[-1] == "RUNNING"
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 1
        assert result.artifacts == ()
    finally:
        await harness.runtime.close()


async def test_same_reuse_key_loads_once(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan(job_id="00000000-0000-4000-8000-000000000001", fence="fence-1")
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        progress, emit = collector()
        second = fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2")
        await harness.runtime.execute(second, emit)

        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 2
        assert [item.phase for item in progress] == ["RUNNING", "RUNNING"]
        assert (await harness.status())["state"] == "RESERVED"
    finally:
        await harness.runtime.close()


async def test_different_reuse_key_waits_for_verified_reclaim(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan(reuse_key="mock:image:1:fp32", fence="fence-1")
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(
            job_id="00000000-0000-4000-8000-000000000002",
            fence="fence-2",
            reuse_key="mock:audio:1:fp32",
        )
        await harness.runtime.execute(second, noop_emit)

        assert harness.events == [
            "unit.start",
            "adapter.load:mock:image:1:fp32",
            "adapter.run:00000000-0000-4000-8000-000000000001",
            "unit.stop",
            "unit.start",
            "adapter.load:mock:audio:1:fp32",
            "adapter.run:00000000-0000-4000-8000-000000000002",
        ]
        assert len(harness.adapter.load_calls) == 2
    finally:
        await harness.runtime.close()


async def test_timeout_stops_the_worker_and_maps_the_fault(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        gate = asyncio.Event()
        harness.adapter.run_gate = gate
        plan = fake_plan(timeout_seconds=5)
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        harness.advance(6)
        await harness.tick()

        with pytest.raises(RuntimeFault) as excinfo:
            await task
        assert excinfo.value.code == "TIMEOUT"
        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_memory_error_is_gpu_oom_and_discards_the_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_error = MemoryError()
        plan = fake_plan()
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)
        assert excinfo.value.code == "GPU_OOM"
        assert harness.unit.is_active() is False

        # The next job must cold-load: nothing is reused after an OOM.
        harness.adapter.run_error = None
        await harness.runtime.execute(
            fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2"),
            noop_emit,
        )
        assert len(harness.adapter.load_calls) == 2
        assert harness.unit.start_calls == 2
        assert harness.events[:4] == [
            "unit.start",
            "adapter.load:mock:image:1:fp32",
            "adapter.run:00000000-0000-4000-8000-000000000001",
            "unit.stop",
        ]
    finally:
        await harness.runtime.close()


async def test_adapter_gpu_oom_fault_is_preserved(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_error = RuntimeFault("GPU_OOM", "upstream out of memory")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "GPU_OOM"
        assert excinfo.value.public_message == "upstream out of memory"
    finally:
        await harness.runtime.close()


async def test_upstream_fault_is_preserved(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_error = RuntimeFault("UPSTREAM_ERROR", "upstream failed")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "UPSTREAM_ERROR"
        assert harness.unit.is_active() is False
    finally:
        await harness.runtime.close()


async def test_worker_crash_maps_to_worker_crash(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.run_error = RuntimeError("process died")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "WORKER_CRASH"
        assert harness.unit.stop_calls == [15.0]
    finally:
        await harness.runtime.close()


async def test_load_failure_also_reclaims(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.adapter.load_error = RuntimeError("model missing")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "WORKER_CRASH"
        assert harness.adapter.run_calls == []
        assert harness.unit.is_active() is False
    finally:
        await harness.runtime.close()


async def test_unverified_stop_quarantines_the_gpu(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.unit.stop_failures = 1
        harness.adapter.run_error = RuntimeError("process died")
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"

        status = await harness.status()
        assert status["state"] == "QUARANTINED"
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
    finally:
        await harness.runtime.close()


async def test_execute_refuses_a_quarantined_gpu_without_starting(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.unit.stay_active_after_stop = True
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        with pytest.raises(RuntimeFault):
            await harness.runtime.finish(first.fence, keep_warm=False)
        starts = harness.unit.start_calls

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(
                fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2"),
                noop_emit,
            )
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert harness.unit.start_calls == starts
    finally:
        await harness.runtime.close()


async def test_gpu_fences_are_serialised(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        gate = asyncio.Event()
        harness.adapter.run_gate = gate
        first = asyncio.create_task(
            harness.runtime.execute(fake_plan(fence="fence-1"), noop_emit)
        )
        second = asyncio.create_task(
            harness.runtime.execute(
                fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2"),
                noop_emit,
            )
        )
        await wait_until(lambda: bool(harness.adapter.run_calls))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)

        assert harness.adapter.max_active == 1
        assert len(harness.adapter.run_calls) == 2
    finally:
        await harness.runtime.close()


async def test_cpu_lane_executes_without_touching_the_unit(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(lane="cpu", fence="cpu-fence")
        result = await harness.runtime.execute(plan, noop_emit)

        assert result.artifacts == ()
        assert harness.adapter.run_calls == [plan]
        assert harness.adapter.load_calls == []
        assert harness.unit.start_calls == 0
        assert harness.unit.stop_calls == []
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_finish_for_a_cpu_fence_is_a_no_op(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(lane="cpu", fence="cpu-fence")
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        assert harness.unit.stop_calls == []
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_close_is_idempotent(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    await harness.runtime.close()
    await harness.runtime.close()
    assert harness.unit.is_active() is False


async def test_leftover_compute_context_quarantines(tmp_path: Path) -> None:
    unit = FakeUnitController("creation-gpu-worker")
    harness = await make_harness(
        tmp_path, unit=unit, recovery_grace_seconds=0.11
    ).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        # The worker's cgroup PID is still a compute context after the stop.
        unit.add_pids(4242)
        harness.observer.configure(compute_pids=[4242])

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"
    finally:
        await harness.runtime.close()
