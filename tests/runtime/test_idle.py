"""A08: idle unload, deadline extension rules and the stale-timer race."""

from __future__ import annotations

import asyncio
from pathlib import Path

from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.units import FakeUnitController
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


async def test_keep_warm_confirmation_refreshes_the_deadline_once(tmp_path: Path) -> None:
    """CS-11: the idle deadline starts after the success commit.

    The frozen contract has no ``confirm_commit``, so a second
    ``finish(fence, keep_warm=True)`` is the confirmation and refreshes the
    deadline exactly once; a third call must not extend it again.
    """

    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)  # tentative

        harness.advance(50)  # a slow commit
        await harness.runtime.finish(plan.fence, keep_warm=True)  # confirmation

        harness.advance(55)  # 105 s after the tentative keep, 55 s after commit
        await harness.tick()
        assert harness.unit.is_active() is True
        assert harness.unit.stop_calls == []

        harness.advance(30)
        await harness.runtime.finish(plan.fence, keep_warm=True)  # idempotent
        harness.advance(31)  # 61 s after the single confirmation
        await harness.tick()

        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]
    finally:
        await harness.runtime.close()


class UnitAwareObserver(FakeGpuObserver):
    """Reports the warm worker's residency while the unit is active."""

    def __init__(self, unit: FakeUnitController, *, busy_free: int, idle_free: int) -> None:
        super().__init__(total_mib=24576, free_mib=idle_free, temperature_c=50)
        self.unit = unit
        self.busy_free = busy_free
        self.idle_free = idle_free

    def sample(self):
        self.configure(free_mib=self.busy_free if self.unit.is_active() else self.idle_free)
        return super().sample()


async def test_expired_deadline_is_reclaimed_inside_admission(tmp_path: Path) -> None:
    """CS-11: no reuse after the deadline even before the next monitor tick."""

    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        harness.advance(61)  # past the deadline, no tick
        second = fake_plan(fence="after-expiry", job_id="00000000-0000-4000-8000-000000000002")
        assert await harness.runtime.admit(second) is None

        # Admission reclaimed and verified the stale worker before deciding.
        assert harness.unit.stop_calls == [15.0]
        assert harness.unit.is_active() is False
        assert harness.unit.start_calls == 1  # only the first job started a unit

        await harness.runtime.execute(second, noop_emit)
        assert harness.unit.start_calls == 2
        assert len(harness.adapter.load_calls) == 2
    finally:
        await harness.runtime.close()


async def test_admission_before_the_deadline_reuses_the_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        harness.advance(59)
        second = fake_plan(fence="before-expiry", job_id="00000000-0000-4000-8000-000000000002")
        assert await harness.runtime.admit(second) is None
        assert harness.unit.stop_calls == []

        await harness.runtime.execute(second, noop_emit)
        assert harness.unit.start_calls == 1
        assert len(harness.adapter.load_calls) == 1
    finally:
        await harness.runtime.close()


async def test_resident_estimate_survives_a_warm_reuse(tmp_path: Path) -> None:
    """A warm reuse must not overwrite the generation's pre-load free memory."""

    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan(fence="fence-1")
        await harness.runtime.execute(first, noop_emit)
        harness.observer.configure(free_mib=23100)  # 900 MiB resident
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(fence="fence-2", job_id="00000000-0000-4000-8000-000000000002")
        await harness.runtime.execute(second, noop_emit)
        await harness.runtime.finish(second.fence, keep_warm=True)

        harness.observer.configure(free_mib=1200)
        third = fake_plan(fence="fence-3", job_id="00000000-0000-4000-8000-000000000003")
        # max(0, 1024 - 900) + 1024 = 1148 <= 1200: the same worker is reused.
        assert await harness.runtime.admit(third) is None
        assert harness.unit.stop_calls == []
    finally:
        await harness.runtime.close()


async def test_different_key_reclaims_before_the_memory_decision(tmp_path: Path) -> None:
    """CS-11: a key switch is not blocked by the old worker's residency."""

    unit = FakeUnitController("creation-gpu-worker")
    observer = UnitAwareObserver(unit, busy_free=1200, idle_free=24000)
    harness = await make_harness(tmp_path, unit=unit, observer=observer).start()
    try:
        first = fake_plan(peak_vram_mib=1024, reuse_key="mock:image:1:fp32")
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)
        assert (await harness.status())["state"] == "RESIDENT_IDLE"

        # The same key still reuses the resident delta with the low free VRAM.
        same = fake_plan(
            fence="same-key",
            job_id="00000000-0000-4000-8000-000000000002",
            peak_vram_mib=1024,
            reuse_key="mock:image:1:fp32",
        )
        assert await harness.runtime.admit(same) is None
        assert harness.unit.stop_calls == []

        # A different key must reclaim the old worker first, then re-sample.
        other = fake_plan(
            fence="other-key",
            job_id="00000000-0000-4000-8000-000000000003",
            peak_vram_mib=1024,
            reuse_key="mock:audio:1:fp32",
        )
        assert await harness.runtime.admit(other) is None
        assert harness.unit.stop_calls == [15.0]
        assert harness.unit.is_active() is False

        await harness.runtime.execute(other, noop_emit)
        assert harness.unit.start_calls == 2
        assert len(harness.adapter.load_calls) == 2
    finally:
        await harness.runtime.close()


async def test_idle_stop_and_admission_share_one_boundary(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)
        harness.advance(61)

        second = fake_plan(fence="racing", job_id="00000000-0000-4000-8000-000000000002")
        reason, _ = await asyncio.gather(harness.tick(), harness.runtime.admit(second))

        assert reason is None
        assert harness.unit.stop_calls == [15.0]  # exactly one reclaim
        assert harness.unit.is_active() is False
        assert harness.unit.start_calls == 1  # admission never starts a unit
    finally:
        await harness.runtime.close()


async def test_external_compute_stops_a_warm_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        # A real managed worker has a cgroup PID, so its attribution is known
        # and an unrelated external PID can be told apart (R04).
        harness.unit.add_pids(1111)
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
        harness.unit.add_pids(1111)
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.add_compute_pid(777)
        await harness.runtime.finish(plan.fence, keep_warm=True)

        assert harness.unit.stop_calls == [15.0]
        assert (await harness.status())["state"] == "BLOCKED_EXTERNAL"
    finally:
        await harness.runtime.close()
