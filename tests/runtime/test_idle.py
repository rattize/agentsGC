"""A08: idle unload, deadline extension rules and the stale-timer race."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.runtime.conftest import fake_plan, make_harness, noop_emit, wait_until


async def test_idle_worker_is_stopped_after_the_deadline(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        assert (await harness.status())["state"] == "RESIDENT_IDLE"

        harness.advance(59)
        await harness.tick()
        assert harness.unit.is_active() is True
        assert harness.unit.stop_calls == []

        harness.advance(2)
        await harness.tick()

        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]
        status = await harness.status()
        assert status["state"] == "IDLE"
        assert status["reason"] is None
    finally:
        await harness.runtime.close()


async def test_cpu_jobs_and_status_do_not_extend_the_deadline(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.advance(30)
        await harness.runtime.execute(
            fake_plan(
                lane="cpu",
                fence="cpu-fence",
                job_id="00000000-0000-4000-8000-0000000000aa",
            ),
            noop_emit,
        )
        await harness.status()
        await harness.status()

        harness.advance(31)  # 61 seconds after the warm deadline
        await harness.tick()

        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]
    finally:
        await harness.runtime.close()


async def test_admission_before_the_deadline_protects_the_new_job(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan(job_id="00000000-0000-4000-8000-000000000001", fence="fence-1")
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        harness.advance(59)
        assert await harness.runtime.admit(
            fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2")
        ) is None

        gate = asyncio.Event()
        harness.adapter.run_gate = gate
        second = asyncio.create_task(
            harness.runtime.execute(
                fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2"),
                noop_emit,
            )
        )
        await wait_until(lambda: len(harness.adapter.run_calls) == 2)

        # The old idle deadline passes while the job runs: the stale timer must
        # not stop the reclaimed worker.
        harness.advance(5)
        await harness.tick()
        assert harness.unit.is_active() is True
        assert harness.unit.stop_calls == []
        assert not second.done()

        gate.set()
        await second
        assert (await harness.status())["state"] == "RESERVED"
    finally:
        await harness.runtime.close()


async def test_keep_warm_false_stops_immediately(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=False)

        assert harness.unit.stop_calls == [15.0]
        assert harness.unit.is_active() is False
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_keep_warm_false_overrides_a_tentative_keep(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        assert (await harness.status())["state"] == "RESIDENT_IDLE"

        await harness.runtime.finish(plan.fence, keep_warm=False)

        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_repeated_keep_warm_does_not_extend_the_deadline(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.advance(50)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        harness.advance(11)  # 61 seconds after the *first* keep
        await harness.tick()

        assert harness.unit.is_active() is False
    finally:
        await harness.runtime.close()


async def test_external_compute_stops_a_warm_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.observer.add_compute_pid(4321)
        await harness.tick()

        assert harness.unit.is_active() is False
        assert (await harness.status())["state"] == "BLOCKED_EXTERNAL"
    finally:
        await harness.runtime.close()


async def test_thermal_threshold_stops_a_warm_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.observer.configure(temperature_c=84)
        await harness.tick()

        assert harness.unit.is_active() is False
        assert (await harness.status())["state"] == "BLOCKED_THERMAL"
    finally:
        await harness.runtime.close()


async def test_idle_stop_failure_quarantines_without_raising(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.unit.stay_active_after_stop = True
        harness.advance(61)
        await harness.tick()  # must not raise

        status = await harness.status()
        assert status["state"] == "QUARANTINED"
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
    finally:
        await harness.runtime.close()


async def test_after_idle_stop_the_next_job_cold_loads(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        harness.advance(61)
        await harness.tick()

        await harness.runtime.execute(
            fake_plan(job_id="00000000-0000-4000-8000-000000000002", fence="fence-2"),
            noop_emit,
        )

        assert len(harness.adapter.load_calls) == 2
        assert harness.unit.start_calls == 2
        assert harness.events == [
            "unit.start",
            "adapter.load:mock:image:1:fp32",
            "adapter.run:00000000-0000-4000-8000-000000000001",
            "unit.stop",
            "unit.start",
            "adapter.load:mock:image:1:fp32",
            "adapter.run:00000000-0000-4000-8000-000000000002",
        ]
    finally:
        await harness.runtime.close()


async def test_hot_gpu_is_not_kept_warm(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.configure(temperature_c=85)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "BLOCKED_THERMAL"
    finally:
        await harness.runtime.close()


async def test_external_compute_at_finish_is_not_kept_warm(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.add_compute_pid(777)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "BLOCKED_EXTERNAL"
    finally:
        await harness.runtime.close()
