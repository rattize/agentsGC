"""A04/A07: GPU admission boundaries; CPU is never blocked by the GPU."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from tests.runtime.conftest import fake_plan, make_harness, noop_emit


async def test_cpu_lane_admits_regardless_of_gpu_state(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(compute_pids=[4242])
        assert await harness.runtime.admit(fake_plan(lane="gpu")) == "gpu_external"
        assert await harness.runtime.admit(fake_plan(lane="cpu")) is None
        assert await harness.runtime.admit(fake_plan(lane="remote")) is None

        harness.observer.fail(10)
        assert await harness.runtime.admit(fake_plan(lane="gpu")) == "gpu_offline"
        assert await harness.runtime.admit(fake_plan(lane="cpu")) is None
    finally:
        await harness.runtime.close()


async def test_external_compute_blocks_gpu_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.add_compute_pid(1234)
        assert await harness.runtime.admit(fake_plan()) == "gpu_external"

        status = await harness.status()
        assert status["state"] == "BLOCKED_EXTERNAL"
        assert status["external_compute_count"] == 1

        harness.observer.remove_compute_pid(1234)
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_external_pids_are_never_signalled(tmp_path: Path, monkeypatch) -> None:
    def forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("an external PID must never be signalled")

    monkeypatch.setattr(os, "kill", forbidden)
    monkeypatch.setattr(os, "killpg", forbidden, raising=False)

    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(compute_pids=[999, 1000], graphics_pids=[1001])
        for _ in range(3):
            assert await harness.runtime.admit(fake_plan()) == "gpu_external"
        await harness.tick()
        await harness.status()

        # No managed unit was started or stopped, and no PID was signalled.
        assert harness.unit.start_calls == 0
        assert harness.unit.stop_calls == []
        assert harness.observer.samples[-1].compute_pids == frozenset({999, 1000})
    finally:
        await harness.runtime.close()


async def test_insufficient_vram_blocks_gpu_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(free_mib=1500)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"

        # peak + warm headroom (1024) fits from 2048 MiB upwards.
        harness.observer.configure(free_mib=2047)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"
        harness.observer.configure(free_mib=2048)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) is None
    finally:
        await harness.runtime.close()


async def test_unqualified_profile_is_refused(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=None)) == "gpu_memory"
    finally:
        await harness.runtime.close()


async def test_thermal_limit_blocks_until_two_cool_samples(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(temperature_c=86)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert (await harness.status())["state"] == "BLOCKED_THERMAL"

        harness.observer.configure(temperature_c=74)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert await harness.runtime.admit(fake_plan()) is None
        assert (await harness.status())["state"] == "IDLE"

        # Above the release threshold but below the limit: still blocked and
        # the release counter restarts.
        harness.observer.configure(temperature_c=86)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        harness.observer.configure(temperature_c=78)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        harness.observer.configure(temperature_c=70)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert await harness.runtime.admit(fake_plan()) is None
    finally:
        await harness.runtime.close()


async def test_missing_sample_blocks_gpu_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.fail(1)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        assert await harness.runtime.admit(fake_plan()) is None

        harness.observer.fail(3)
        await harness.status()
        await harness.status()
        assert (await harness.status())["state"] == "OFFLINE"

        harness.observer.clear_failures()
        assert await harness.runtime.admit(fake_plan()) is None
        assert (await harness.status())["state"] == "IDLE"
    finally:
        await harness.runtime.close()


async def test_stale_sample_blocks_gpu_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.configure(observed_at=harness.clock.now())
        assert await harness.runtime.admit(fake_plan()) is None

        harness.advance(7)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        assert (await harness.status())["state"] == "OFFLINE"
    finally:
        await harness.runtime.close()


async def test_quarantined_gpu_blocks_admission(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.unit.stay_active_after_stop = True
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        with pytest.raises(RuntimeFault) as excinfo:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert excinfo.value.code == "CLEANUP_UNVERIFIED"

        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
        assert await harness.runtime.admit(fake_plan(lane="cpu")) is None
        status = await harness.status()
        assert status["state"] == "QUARANTINED"
        assert status["reason"] == "worker cleanup could not be verified"
    finally:
        await harness.runtime.close()


async def test_admission_never_starts_the_unit(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        for _ in range(3):
            await harness.runtime.admit(fake_plan())
        assert harness.unit.start_calls == 0
        assert harness.unit.stop_calls == []
    finally:
        await harness.runtime.close()


async def test_warm_reuse_needs_only_the_resident_delta(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan(peak_vram_mib=1024, reuse_key="mock:image:1:fp32")
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.configure(free_mib=23100)  # 900 MiB resident
        await harness.runtime.finish(plan.fence, keep_warm=True)

        harness.observer.configure(free_mib=1100)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"
        harness.observer.configure(free_mib=1200)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) is None

        # A different reuse key needs the full peak again.
        harness.observer.configure(free_mib=1500)
        other = fake_plan(peak_vram_mib=1024, reuse_key="mock:audio:1:fp32")
        assert await harness.runtime.admit(other) == "gpu_memory"
    finally:
        await harness.runtime.close()


async def test_admission_precedence(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        # External compute wins over thermal and memory.
        harness.observer.configure(
            compute_pids=[321], temperature_c=90, free_mib=0
        )
        assert await harness.runtime.admit(fake_plan()) == "gpu_external"

        # A missing sample wins over external compute: nothing is trusted.
        harness.observer.fail(1)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"

        # Thermal wins over memory.
        harness.observer.configure(compute_pids=[], temperature_c=90, free_mib=0)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"

        # Thermal release needs two cool samples before memory is evaluated.
        harness.observer.configure(temperature_c=50, free_mib=0)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert await harness.runtime.admit(fake_plan()) == "gpu_memory"
    finally:
        await harness.runtime.close()
