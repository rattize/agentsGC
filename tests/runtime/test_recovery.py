"""A06/A08: startup reconciliation and quarantine recovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from tests.runtime.conftest import (
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
    runtime_settings,
)
from studio.core.clock import FakeClock
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController


async def test_start_reclaims_every_known_unit(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True, pids=[101], events=[])
    harness = make_harness(tmp_path, unit=unit)

    await harness.start()

    assert harness.boot_stop_calls == [15.0]
    assert unit.is_active() is False
    assert (await harness.status())["state"] == "IDLE"
    await harness.runtime.close()


async def test_start_quarantines_an_unreclaimable_unit(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True, pids=[101])
    unit.stay_active_after_stop = True
    harness = make_harness(tmp_path, unit=unit)

    await harness.start()  # start itself succeeds: CPU work stays available

    status = await harness.status()
    assert status["state"] == "QUARANTINED"
    assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"

    # CPU lanes keep working while the GPU is quarantined.
    await harness.runtime.execute(fake_plan(lane="cpu", fence="cpu-fence"), noop_emit)
    assert harness.adapter.run_calls
    assert unit.start_calls == 0

    await harness.runtime.close()


async def test_recovery_after_the_operator_cleans_the_unit(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True, pids=[101])
    unit.stay_active_after_stop = True
    observer = FakeGpuObserver()
    first = make_harness(tmp_path, unit=unit, observer=observer)
    await first.start()
    assert (await first.status())["state"] == "QUARANTINED"

    # A GPU job is refused while the GPU is isolated.
    with pytest.raises(RuntimeFault) as excinfo:
        await first.runtime.execute(fake_plan(), noop_emit)
    assert excinfo.value.code == "CLEANUP_UNVERIFIED"
    assert unit.start_calls == 0

    await first.runtime.close()
    unit.clear()  # operator repaired the unit

    second = make_harness(tmp_path, unit=unit, observer=observer)
    await second.start()
    try:
        status = await second.status()
        assert status["state"] == "IDLE"
        assert await second.runtime.admit(fake_plan()) is None
        assert second.boot_stop_calls[-1] == 15.0
    finally:
        await second.runtime.close()


async def test_recovery_requires_the_old_core_to_release_the_lock(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True)
    first = make_harness(tmp_path, unit=unit)
    await first.start()
    unit.clear()

    second = make_harness(tmp_path, unit=unit)
    with pytest.raises(RuntimeFault) as excinfo:
        await second.runtime.start()
    assert excinfo.value.code == "CONFLICT"

    await first.runtime.close()
    await second.runtime.start()
    await second.runtime.close()


async def test_close_is_safe_without_start(tmp_path: Path) -> None:
    harness = make_harness(tmp_path)
    await harness.runtime.close()  # never raises


async def test_close_stops_a_warm_worker(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    plan = fake_plan()
    await harness.runtime.execute(plan, noop_emit)
    await harness.runtime.finish(plan.fence, keep_warm=True)

    await harness.runtime.close()

    assert harness.unit.is_active() is False
    assert harness.unit.stop_calls == [15.0]


async def test_start_reclaims_every_configured_unit(tmp_path: Path) -> None:
    first = FakeUnitController("worker-a", active=True, pids=[11])
    second = FakeUnitController("worker-b", active=True, pids=[22])
    runtime = RuntimeService(
        runtime_settings(tmp_path, unit="worker-a", known_units=["worker-b"]),
        {},
        clock=FakeClock(),
        observer=FakeGpuObserver(),
        units={"worker-a": first, "worker-b": second},
        auto_monitor=False,
    )

    await runtime.start()
    try:
        assert first.stop_calls == [15.0]
        assert second.stop_calls == [15.0]
        assert first.is_active() is False
        assert second.is_active() is False
        assert (await runtime.status())["state"] == "IDLE"
    finally:
        await runtime.close()
