"""R03: ``execute`` re-applies the latest observation at the start decision.

``admit`` can succeed and a condition can collapse before ``execute`` runs.
Every case here changes exactly one input between the two calls and asserts the
unit is never started and the adapter never loads or runs.  The same check must
cover a cold start, a warm reuse and the sample taken after a stale worker was
reclaimed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.runtime import AdmissionWithdrawn
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import fake_plan, make_harness, noop_emit


async def _assert_no_work(harness) -> None:
    assert harness.unit.start_calls == 0
    assert harness.adapter.load_calls == []
    assert harness.adapter.run_calls == []


async def test_normal_cold_start_still_works(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        await harness.runtime.execute(plan, noop_emit)

        assert harness.unit.start_calls == 1
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 1
    finally:
        await harness.runtime.close()


async def test_free_vram_collapse_withdraws_the_cold_start(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(peak_vram_mib=1024)
        assert await harness.runtime.admit(plan) is None
        harness.observer.configure(free_mib=1)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_temperature_collapse_withdraws_the_cold_start(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.configure(temperature_c=90)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_external_compute_collapse_withdraws_the_cold_start(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.add_compute_pid(8080)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_missing_sample_collapse_withdraws_the_cold_start(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.fail(1)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_missing_sample_withdraws_with_the_gpu_offline_reason(tmp_path: Path) -> None:
    """S07: before any side effect the job must requeue, not fail."""

    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.fail(1)

        with pytest.raises(AdmissionWithdrawn) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.wait_reason == "gpu_offline"
        # The public enum is unchanged; Core reads ``wait_reason``.
        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_incomplete_sample_withdraws_with_the_gpu_offline_reason(
    tmp_path: Path,
) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.fail_compute(1)

        with pytest.raises(AdmissionWithdrawn) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.wait_reason == "gpu_offline"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_warm_reuse_with_a_missing_sample_is_a_requeue(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(
            fence="fence-2", job_id="00000000-0000-4000-8000-000000000002"
        )
        assert await harness.runtime.admit(second) is None
        harness.observer.fail(1)

        with pytest.raises(AdmissionWithdrawn) as excinfo:
            await harness.runtime.execute(second, noop_emit)

        assert excinfo.value.wait_reason == "gpu_offline"
        # The warm worker was neither reused nor restarted.
        assert harness.unit.start_calls == 1
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 1
    finally:
        await harness.runtime.close()


async def test_unknown_compute_collapse_withdraws_the_cold_start(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        assert await harness.runtime.admit(plan) is None
        harness.observer.fail_compute(1)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(plan, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        await _assert_no_work(harness)
    finally:
        await harness.runtime.close()


async def test_quarantine_between_admit_and_execute_withdraws_the_start(
    tmp_path: Path,
) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(
            fence="fence-2", job_id="00000000-0000-4000-8000-000000000002"
        )
        harness.advance(59)
        assert await harness.runtime.admit(second) is None

        # The idle monitor's reclaim fails *after* admission succeeded, which
        # quarantines the GPU before the next execute can start anything.
        harness.unit.stay_active_after_stop = True
        harness.advance(2)
        await harness.tick()
        assert (await harness.status())["state"] == "QUARANTINED"

        starts = harness.unit.start_calls
        loads = len(harness.adapter.load_calls)
        runs = len(harness.adapter.run_calls)
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(second, noop_emit)

        assert excinfo.value.code == "CLEANUP_UNVERIFIED"
        assert harness.unit.start_calls == starts
        assert len(harness.adapter.load_calls) == loads
        assert len(harness.adapter.run_calls) == runs
    finally:
        await harness.runtime.close()


async def test_warm_reuse_rechecks_the_latest_sample(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(
            fence="fence-2", job_id="00000000-0000-4000-8000-000000000002"
        )
        assert await harness.runtime.admit(second) is None
        # The warm resident delta plus headroom no longer fits.
        harness.observer.configure(free_mib=1)

        starts = harness.unit.start_calls
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(second, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        assert harness.unit.start_calls == starts
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 1
    finally:
        await harness.runtime.close()


async def test_warm_reuse_rechecks_external_compute(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        second = fake_plan(
            fence="fence-2", job_id="00000000-0000-4000-8000-000000000002"
        )
        assert await harness.runtime.admit(second) is None
        harness.observer.add_compute_pid(8080)

        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(second, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        assert len(harness.adapter.run_calls) == 1
    finally:
        await harness.runtime.close()


async def test_post_stop_resample_blocks_the_replacement_start(tmp_path: Path) -> None:
    """A stale worker is reclaimed, then the fresh sample refuses the new start."""

    unit = FakeUnitController("creation-gpu-worker")
    harness = await make_harness(tmp_path, unit=unit).start()
    try:
        unit.add_pids(1111)
        first = fake_plan(reuse_key="mock:image:1:fp32")
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)

        # The replacement needs a different reuse key, so execute must stop the
        # warm worker first.  The *post-stop* sample is the one that decides.
        harness.observer.configure(free_mib=1)
        second = fake_plan(
            fence="fence-2",
            job_id="00000000-0000-4000-8000-000000000002",
            reuse_key="mock:audio:1:fp32",
        )
        starts = unit.start_calls
        loads = len(harness.adapter.load_calls)
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.execute(second, noop_emit)

        assert excinfo.value.code == "INTERNAL"
        assert unit.stop_calls == [15.0]
        assert unit.start_calls == starts
        assert len(harness.adapter.load_calls) == loads
        assert len(harness.adapter.run_calls) == 1
    finally:
        await harness.runtime.close()
