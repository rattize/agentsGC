"""R04: pre-stop cgroup attribution is retained through stop verification.

A stop may only be reported clean when the GPU has no residual compute context,
or when the pre-stop cgroup read proved the worker's PIDs and the surviving PIDs
are disjoint from them.  Unknown attribution plus surviving compute is a leak:
``CLEANUP_UNVERIFIED`` and ``QUARANTINED``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.core.clock import FakeClock
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.state import Worker
from studio.runtime.units import FakeUnitController, UnitError
from tests.runtime.conftest import (
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
    runtime_settings,
)


class CgroupUnavailableWhileActive(FakeUnitController):
    """The cgroup cannot be read while the unit is active (the R04 fixture)."""

    def cgroup_pids(self):
        if self.is_active():
            raise UnitError("fixture cannot attribute the running worker")
        return super().cgroup_pids()


async def test_pre_stop_cgroup_failure_with_surviving_compute_quarantines(
    tmp_path: Path,
) -> None:
    unit = CgroupUnavailableWhileActive(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit, recovery_grace_seconds=0.11).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.add_compute_pid(8081)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert unit.is_active() is False
        assert unit.cgroup_pids() == ()
        status = await harness.status()
        assert status["state"] == "QUARANTINED"
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
    finally:
        await harness.runtime.close()


async def test_empty_pre_stop_cgroup_is_not_attribution(tmp_path: Path) -> None:
    """An empty read while the unit is active cannot excuse a residual context."""

    unit = FakeUnitController(UNIT_NAME)  # active after execute, but no cgroup PIDs
    harness = await make_harness(tmp_path, unit=unit, recovery_grace_seconds=0.11).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.add_compute_pid(8082)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"
    finally:
        await harness.runtime.close()


async def test_known_attribution_with_unrelated_compute_is_verified(
    tmp_path: Path,
) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        unit.add_pids(1111)  # proven attribution for this worker
        harness.observer.configure(compute_pids=[999])  # unrelated external context

        await harness.runtime.finish(plan.fence, keep_warm=False)

        assert unit.is_active() is False
        status = await harness.status()
        # The stop was verified; the unrelated process only blocks new work.
        assert status["state"] == "BLOCKED_EXTERNAL"
        assert status["reason"] == "external GPU compute detected"
        assert await harness.runtime.admit(fake_plan()) == "gpu_external"
    finally:
        await harness.runtime.close()


async def test_attributed_residual_compute_is_never_a_verified_stop(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit, recovery_grace_seconds=0.11).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        unit.add_pids(4242)
        harness.observer.configure(compute_pids=[4242])

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"
    finally:
        await harness.runtime.close()


async def test_empty_compute_after_stop_is_a_verified_stop(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        unit.add_pids(1111)  # attribution is known, but the context really is gone

        await harness.runtime.finish(plan.fence, keep_warm=False)

        assert unit.is_active() is False
        assert (await harness.status())["state"] == "IDLE"
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_clean_restart_clears_the_attribution_quarantine(tmp_path: Path) -> None:
    unit = CgroupUnavailableWhileActive(UNIT_NAME)
    observer = FakeGpuObserver()
    first = await make_harness(tmp_path, unit=unit, observer=observer).start()
    plan = fake_plan()
    await first.runtime.execute(plan, noop_emit)
    observer.add_compute_pid(8081)
    with pytest.raises(RuntimeFault) as excinfo:
        await first.runtime.finish(plan.fence, keep_warm=False)
    assert excinfo.value.code == "CLEANUP_UNVERIFIED"
    assert (await first.status())["state"] == "QUARANTINED"
    await first.runtime.close()

    # The operator repairs the unit and the leaked context is gone.
    unit.clear()
    observer.configure(compute_pids=[])
    fresh = await make_harness(tmp_path, unit=unit, observer=observer).start()
    try:
        assert (await fresh.status())["state"] == "IDLE"
        assert await fresh.runtime.admit(fake_plan()) is None
        await fresh.runtime.execute(fake_plan(), noop_emit)
        assert fresh.unit.start_calls == 1
    finally:
        await fresh.runtime.close()


async def test_startup_reclaim_with_unknown_attribution_quarantines(
    tmp_path: Path,
) -> None:
    unit = CgroupUnavailableWhileActive(UNIT_NAME, active=True, pids=[11])
    observer = FakeGpuObserver(compute_pids=(11,))
    harness = make_harness(tmp_path, unit=unit, observer=observer)
    await harness.start()
    try:
        assert unit.is_active() is False
        assert (await harness.status())["state"] == "QUARANTINED"
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
        assert unit.start_calls == 0
    finally:
        await harness.runtime.close()


async def test_startup_reclaim_with_known_attribution_and_external_compute(
    tmp_path: Path,
) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True, pids=[11])
    observer = FakeGpuObserver(compute_pids=(999,))
    harness = make_harness(tmp_path, unit=unit, observer=observer)
    await harness.start()
    try:
        assert unit.is_active() is False
        assert (await harness.status())["state"] == "BLOCKED_EXTERNAL"
        assert await harness.runtime.admit(fake_plan()) == "gpu_external"
    finally:
        await harness.runtime.close()


async def test_startup_reclaim_of_an_inactive_unit_keeps_external_compute(
    tmp_path: Path,
) -> None:
    """Nothing ran under an already-inactive unit, so compute is external."""

    unit = FakeUnitController(UNIT_NAME, active=False)
    observer = FakeGpuObserver(compute_pids=(999,))
    harness = make_harness(tmp_path, unit=unit, observer=observer)
    await harness.start()
    try:
        status = await harness.status()
        assert status["state"] == "BLOCKED_EXTERNAL"
        assert status["reason"] == "external GPU compute detected"
        assert await harness.runtime.admit(fake_plan()) == "gpu_external"
    finally:
        await harness.runtime.close()


async def test_two_units_do_not_cross_attribute(tmp_path: Path) -> None:
    first = FakeUnitController("worker-a")
    second = FakeUnitController("worker-b")
    runtime = RuntimeService(
        runtime_settings(tmp_path, unit="worker-a", known_units=["worker-b"]),
        {},
        clock=FakeClock(),
        observer=FakeGpuObserver(compute_pids=(11,)),
        units={"worker-a": first, "worker-b": second},
        auto_monitor=False,
    )
    try:
        worker_a = Worker(reuse_key="", generation=0, unit_name="worker-a")
        worker_a.pids = frozenset({11})
        worker_a.attribution_known = True
        worker_b = Worker(reuse_key="", generation=0, unit_name="worker-b")
        worker_b.pids = frozenset({22})
        worker_b.attribution_known = True

        # PID 11 is worker-a's own residual context, but it is external to
        # worker-b.  Per-worker attribution must keep the two apart.
        assert await runtime._verify(first, worker_a) is False
        assert await runtime._verify(second, worker_b) is True
    finally:
        await runtime.close()
