"""CS-02: unknown observation, unit or cgroup evidence never counts as success.

Every test here injects one kind of missing evidence and asserts the fail-closed
outcome: GPU work is refused, CPU work keeps running, the state becomes
``QUARANTINED`` (or ``OFFLINE`` before any ownership was taken), and only an
explicit clean restart recovers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import (
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
)


def _cpu_plan(fence: str = "cpu-fence"):
    return fake_plan(
        lane="cpu",
        fence=fence,
        job_id="00000000-0000-4000-8000-0000000000aa",
    )


async def _assert_gpu_is_closed(harness) -> None:
    status = await harness.status()
    assert status["state"] == "QUARANTINED"
    assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
    starts = harness.unit.start_calls
    with pytest.raises(RuntimeFault) as excinfo:
        await harness.runtime.execute(
            fake_plan(fence="blocked-fence", job_id="00000000-0000-4000-8000-0000000000bb"),
            noop_emit,
        )
    assert excinfo.value.code == "CLEANUP_UNVERIFIED"
    assert harness.unit.start_calls == starts
    # CPU work is never blocked by GPU evidence.
    await harness.runtime.execute(_cpu_plan(), noop_emit)


async def _clean_restart(tmp_path: Path, harness) -> None:
    await harness.runtime.close()
    harness.unit.clear()
    harness.observer.clear_failures()
    harness.observer.configure(compute_pids=[])
    harness.unit.state_error = False
    harness.unit.cgroup_error = False
    fresh = await make_harness(
        tmp_path, unit=harness.unit, observer=harness.observer
    ).start()
    try:
        assert await fresh.runtime.admit(fake_plan()) is None
        await fresh.runtime.execute(
            fake_plan(fence="after-restart", job_id="00000000-0000-4000-8000-0000000000cc"),
            noop_emit,
        )
        assert fresh.unit.start_calls == 1
    finally:
        await fresh.runtime.close()


async def test_total_nvml_failure_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.fail(100)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert harness.unit.stop_calls == [15.0]

        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_compute_query_failure_blocks_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.fail_compute(100)

        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        status = await harness.status()
        assert status["state"] == "OFFLINE"
        assert status["reason"] == "GPU compute state is unavailable"
        assert status["external_compute_count"] is None

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "INTERNAL"
        assert harness.unit.start_calls == 0

        # CPU work continues while the GPU evidence is unknown.
        await harness.runtime.execute(_cpu_plan(), noop_emit)

        harness.observer.clear_failures()
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_compute_query_failure_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.fail_compute(100)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=True)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_unknown_temperature_blocks_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(temperature_c=None)

        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        status = await harness.status()
        assert status["state"] == "OFFLINE"
        assert status["reason"] == "GPU temperature is unavailable"
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "INTERNAL"
        assert harness.unit.start_calls == 0

        harness.observer.configure(temperature_c=50)
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_unknown_temperature_is_not_kept_warm(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.configure(temperature_c=None)

        await harness.runtime.finish(plan.fence, keep_warm=True)

        # The compute context is known to be gone, so this is a verified stop:
        # no quarantine, but never a warm worker while the evidence is partial.
        assert harness.unit.stop_calls == [15.0]
        assert harness.unit.is_active() is False
        assert (await harness.status())["state"] == "OFFLINE"
    finally:
        await harness.runtime.close()


async def test_unit_state_query_failure_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.unit.state_error = True

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_cgroup_query_failure_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.unit.cgroup_error = True

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_nested_cgroup_residual_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        # Only the nested cgroup survives the stop; the unit itself is inactive.
        unit.leftover_child_pids = (4242,)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        # The unit itself is inactive: only the nested cgroup proves a leak.
        assert unit.is_active() is False
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_attributed_compute_residual_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        # The worker's cgroup PID is recorded before the stop and is still a
        # compute context afterwards, even though the cgroup is now empty.
        unit.add_pids(4242)
        harness.observer.configure(compute_pids=[4242])

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert unit.is_active() is False
        assert unit.cgroup_pids() == ()
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_stop_command_failure_is_not_proof_of_cleanup(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.unit.stop_failures = 1

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        await _assert_gpu_is_closed(harness)
        await _clean_restart(tmp_path, harness)
    finally:
        await harness.runtime.close()


async def test_unknown_evidence_is_not_reused_after_a_restart(tmp_path: Path) -> None:
    """A quarantined start is only reopened by an explicit clean restart."""

    unit = FakeUnitController(UNIT_NAME)
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        # The start activates the unit and loses its acknowledgement; the stop
        # that follows cannot verify the reclaim.
        unit.start_fail_after_activation = True
        unit.stay_active_after_stop = True
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(fake_plan(), noop_emit)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert (await harness.status())["state"] == "QUARANTINED"

        # The operator repairs the unit, but the running Core stays closed.
        starts = harness.unit.start_calls
        unit.clear()
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
        assert harness.unit.start_calls == starts
    finally:
        await harness.runtime.close()

    fresh = await make_harness(tmp_path, unit=unit).start()
    try:
        assert await fresh.runtime.admit(fake_plan()) is None
        await fresh.runtime.execute(fake_plan(), noop_emit)
        assert fresh.unit.start_calls == 1
    finally:
        await fresh.runtime.close()
