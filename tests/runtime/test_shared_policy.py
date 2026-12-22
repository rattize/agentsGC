"""A07/A16-D01: strict vs opt-in shared external-compute GPU admission."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from studio.contracts.runtime import RuntimeFault
from studio.runtime.config import ConfigError, parse_settings
from studio.runtime.runtime import AdmissionWithdrawn
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import (
    CONTRACTS,
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
    runtime_settings,
    wait_until,
)


EXTERNAL_PIDS = (9101, 9102, 9103, 9104, 9105, 9106, 9107)
SECOND_PLAN = fake_plan(
    fence="fence-2",
    job_id="00000000-0000-4000-8000-000000000002",
)
THIRD_PLAN = fake_plan(
    fence="fence-3",
    job_id="00000000-0000-4000-8000-000000000003",
)


async def _harness(tmp_path: Path, policy: str, **overrides: object):
    root = tmp_path / f"{policy}-isolated"
    root.mkdir()
    return await make_harness(
        root, external_compute_policy=policy, **overrides
    ).start()


@pytest.fixture(scope="module")
def gpu_validator() -> Draft202012Validator:
    schema = json.loads((CONTRACTS / "schemas" / "types.json").read_text(encoding="utf-8"))
    selected = dict(schema)
    selected["$ref"] = "#/$defs/Gpu"
    return Draft202012Validator(selected, format_checker=FormatChecker())


def test_policy_configuration_defaults_to_strict_and_validates_values() -> None:
    assert parse_settings({"mode": "fake"}).external_compute_policy == "strict"
    assert (
        parse_settings({"mode": "fake", "external_compute_policy": "shared"})
        .external_compute_policy
        == "shared"
    )
    assert (
        parse_settings({"mode": "fake", "external_compute_policy": " shared "})
        .external_compute_policy
        == "shared"
    )
    for bad in ("exclusive", "Strict", "", "  ", None, 1, True, ["shared"]):
        with pytest.raises(ConfigError):
            parse_settings({"mode": "fake", "external_compute_policy": bad})


async def test_invalid_policy_is_rejected_before_lock_or_unit_actions(tmp_path: Path) -> None:
    harness = make_harness(tmp_path, external_compute_policy="exclusive")
    with pytest.raises(RuntimeFault) as excinfo:
        await harness.runtime.start()
    assert excinfo.value.code == "INTERNAL"
    assert excinfo.value.public_message == "Runtime configuration is invalid"
    assert harness.unit.start_calls == 0
    assert harness.unit.stop_calls == []
    await harness.runtime.close()


async def test_shared_admits_seven_external_contexts_while_strict_blocks(
    tmp_path: Path, monkeypatch, gpu_validator
) -> None:
    def forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("an external PID must never be signalled")

    monkeypatch.setattr(os, "kill", forbidden)
    monkeypatch.setattr(os, "killpg", forbidden, raising=False)

    strict = await _harness(tmp_path, "strict")
    shared = await _harness(tmp_path, "shared")
    try:
        for harness in (strict, shared):
            harness.observer.configure(
                compute_pids=EXTERNAL_PIDS, free_mib=22266, temperature_c=32
            )

        strict_status = await strict.status()
        assert gpu_validator.is_valid(strict_status)
        assert strict_status["state"] == "BLOCKED_EXTERNAL"
        assert strict_status["external_compute_count"] == 7
        assert strict_status["reason"] == "external GPU compute detected"
        strict_plan = fake_plan()
        assert await strict.runtime.admit(strict_plan) == "gpu_external"
        with pytest.raises(AdmissionWithdrawn) as strict_fault:
            await strict.runtime.execute(strict_plan, noop_emit)
        assert strict_fault.value.wait_reason == "gpu_external"
        assert strict_fault.value.code == "INTERNAL"
        assert strict.unit.start_calls == 0
        assert strict.adapter.load_calls == [] and strict.adapter.run_calls == []
        assert strict.observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)

        shared_status = await shared.status()
        assert gpu_validator.is_valid(shared_status)
        assert shared_status["state"] == "IDLE"
        assert shared_status["external_compute_count"] == 7
        assert shared_status["reason"] is None
        plan = fake_plan()
        assert await shared.runtime.admit(plan) is None
        await shared.runtime.execute(plan, noop_emit)
        assert shared.unit.start_calls == 1
        assert len(shared.adapter.load_calls) == 1
        assert len(shared.adapter.run_calls) == 1
        reserved = await shared.status()
        assert reserved["state"] == "RESERVED"
        assert reserved["external_compute_count"] == 7
        await shared.runtime.finish(plan.fence, keep_warm=True)
        resident = await shared.status()
        assert gpu_validator.is_valid(resident)
        assert resident["state"] == "RESIDENT_IDLE"
        assert resident["external_compute_count"] == 7
        assert resident["reason"] == "worker kept warm"
        assert shared.unit.stop_calls == []
        await shared.runtime.tick()
        assert shared.unit.is_active() is True
        assert (await shared.status())["state"] == "RESIDENT_IDLE"
        assert shared.observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)
    finally:
        await strict.runtime.close()
        await shared.runtime.close()


@pytest.mark.parametrize("policy", ["strict", "shared"])
async def test_both_policies_deny_invalid_evidence_thermal_memory_and_quarantine(
    tmp_path: Path, policy: str
) -> None:
    harness = await _harness(tmp_path, policy)
    try:
        # Missing and stale observations (with enough capacity otherwise).
        harness.observer.fail(1)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        harness.observer.configure(observed_at=harness.clock.now())
        await harness.status()
        harness.advance(7)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        harness.observer.configure(observed_at=None)
        harness.observer.clear_failures()
        await harness.status()

        # Incomplete compute evidence is not "zero external".
        harness.observer.fail_compute(1)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        harness.observer.clear_failures()
        await harness.status()

        # Thermal block and two-sample hysteresis apply to both policies.
        harness.observer.configure(temperature_c=86)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        assert (await harness.status())["state"] == "BLOCKED_THERMAL"
        harness.observer.configure(temperature_c=74)
        assert await harness.runtime.admit(fake_plan()) == "gpu_thermal"
        harness.observer.configure(temperature_c=50)
        assert await harness.runtime.admit(fake_plan()) is None

        # Capacity: measured peak + configured headroom, exact boundary.
        harness.observer.configure(free_mib=2047)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"
        harness.observer.configure(free_mib=2048)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) is None
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=None)) == "gpu_memory"

        # Quarantine blocks admission and preserves CPU availability.
        harness.unit.stay_active_after_stop = True
        plan = fake_plan(fence="fence-quarantine")
        await harness.runtime.execute(plan, noop_emit)
        with pytest.raises(RuntimeFault) as fault:
            await harness.runtime.finish(plan.fence, keep_warm=False)
        assert fault.value.code == "CLEANUP_UNVERIFIED"
        assert await harness.runtime.admit(fake_plan()) == "gpu_quarantined"
        assert await harness.runtime.admit(fake_plan(lane="cpu")) is None
    finally:
        await harness.runtime.close()


async def test_shared_external_contexts_do_not_bypass_thermal_or_memory_denials(
    tmp_path: Path,
) -> None:
    harness = await _harness(tmp_path, "shared")
    try:
        harness.observer.configure(
            compute_pids=EXTERNAL_PIDS, free_mib=22266, temperature_c=32
        )
        assert (await harness.status())["state"] == "IDLE"
        harness.observer.configure(free_mib=2047)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"
        harness.observer.configure(free_mib=22266, temperature_c=90)
        assert await harness.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_thermal"
        assert (await harness.status())["state"] == "BLOCKED_THERMAL"
        harness.observer.configure(temperature_c=32)
        harness.observer.fail_compute(1)
        assert await harness.runtime.admit(fake_plan()) == "gpu_offline"
        await harness.runtime.tick()
        assert harness.unit.start_calls == 0 and harness.unit.stop_calls == []
    finally:
        await harness.runtime.close()


async def test_shared_execute_recheck_and_resident_worker_policy(
    tmp_path: Path, monkeypatch
) -> None:
    def forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("an external PID must never be signalled")

    monkeypatch.setattr(os, "kill", forbidden)
    monkeypatch.setattr(os, "killpg", forbidden, raising=False)
    harness = await _harness(tmp_path, "shared")
    try:
        harness.unit.add_pids(1111)
        harness.observer.configure(
            compute_pids=EXTERNAL_PIDS, free_mib=4096, temperature_c=32
        )
        plan = fake_plan(peak_vram_mib=1024, reuse_key="mock:image:1:fp32")
        assert await harness.runtime.admit(plan) is None

        # External allocation collapses the headroom before execution: the
        # fresh execute check withdraws with gpu_memory and starts nothing.
        harness.observer.configure(free_mib=2047)
        with pytest.raises(AdmissionWithdrawn) as fault:
            await harness.runtime.execute(plan, noop_emit)
        assert fault.value.wait_reason == "gpu_memory"
        assert harness.unit.start_calls == 0
        assert harness.adapter.load_calls == [] and harness.adapter.run_calls == []
        assert harness.observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)

        # Exact peak + headroom fits and starts/reuses the single worker even
        # while all seven external contexts remain present.
        harness.observer.configure(free_mib=2048)
        assert await harness.runtime.admit(plan) is None
        await harness.runtime.execute(plan, noop_emit)
        assert harness.unit.start_calls == 1
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 1
        await harness.runtime.finish(plan.fence, keep_warm=True)
        status = await harness.status()
        assert status["state"] == "RESIDENT_IDLE"
        assert status["external_compute_count"] == 7
        assert harness.unit.stop_calls == []
        await harness.runtime.tick()
        assert harness.unit.is_active() is True

        # Warm reuse is budgeted against the full qualified peak + safety
        # margin, not the resident delta, and is rechecked before use.
        harness.observer.configure(free_mib=2047)
        assert await harness.runtime.admit(SECOND_PLAN) == "gpu_memory"
        with pytest.raises(AdmissionWithdrawn) as warm_fault:
            await harness.runtime.execute(SECOND_PLAN, noop_emit)
        assert warm_fault.value.wait_reason == "gpu_memory"
        assert len(harness.adapter.run_calls) == 1
        assert harness.unit.stop_calls == []

        harness.observer.configure(free_mib=2048)
        assert await harness.runtime.admit(SECOND_PLAN) is None
        await harness.runtime.execute(SECOND_PLAN, noop_emit)
        assert harness.unit.start_calls == 1
        assert len(harness.adapter.load_calls) == 1
        assert len(harness.adapter.run_calls) == 2
        await harness.runtime.finish(SECOND_PLAN.fence, keep_warm=True)

        # Another external allocation after admit and before the next warm
        # reuse is withdrawn by execute without any unit/adapter action.
        harness.observer.configure(free_mib=3000)
        assert await harness.runtime.admit(THIRD_PLAN) is None
        harness.observer.configure(free_mib=2047)
        with pytest.raises(AdmissionWithdrawn) as third_fault:
            await harness.runtime.execute(THIRD_PLAN, noop_emit)
        assert third_fault.value.wait_reason == "gpu_memory"
        assert len(harness.adapter.run_calls) == 2
    finally:
        await harness.runtime.close()


async def test_shared_vs_strict_warm_reuse_capacity_formula(tmp_path: Path) -> None:
    overrides = {"warm_vram_headroom_mib": 1024}
    strict = await _harness(tmp_path, "strict", **overrides)
    shared = await _harness(tmp_path, "shared", **overrides)
    try:
        for harness in (strict, shared):
            plan = fake_plan(peak_vram_mib=1024)
            await harness.runtime.execute(plan, noop_emit)
            harness.observer.configure(free_mib=23100)  # 900 MiB resident
            await harness.runtime.finish(plan.fence, keep_warm=True)
            harness.observer.configure(free_mib=1600)
        # strict: max(0, 1024 - 900) + 1024 = 1148 <= 1600.
        assert await strict.runtime.admit(fake_plan(peak_vram_mib=1024)) is None
        # shared: full 1024 + 1024 = 2048 > 1600.
        assert await shared.runtime.admit(fake_plan(peak_vram_mib=1024)) == "gpu_memory"
        shared.observer.configure(free_mib=2048)
        assert await shared.runtime.admit(fake_plan(peak_vram_mib=1024)) is None
    finally:
        await strict.runtime.close()
        await shared.runtime.close()


async def test_shared_keeps_resident_on_external_but_strict_still_evicts(
    tmp_path: Path,
) -> None:
    strict = await _harness(tmp_path, "strict")
    shared = await _harness(tmp_path, "shared")
    try:
        strict.unit.add_pids(1111)
        strict_plan = fake_plan()
        await strict.runtime.execute(strict_plan, noop_emit)
        await strict.runtime.finish(strict_plan.fence, keep_warm=True)
        strict.observer.add_compute_pid(4321)
        await strict.runtime.tick()
        assert strict.unit.is_active() is False
        assert strict.unit.stop_calls == [15.0]
        assert (await strict.status())["state"] == "BLOCKED_EXTERNAL"

        shared.unit.add_pids(1111)
        shared_plan = fake_plan()
        await shared.runtime.execute(shared_plan, noop_emit)
        shared.observer.add_compute_pid(4321)
        await shared.runtime.finish(shared_plan.fence, keep_warm=True)
        assert shared.unit.is_active() is True and shared.unit.stop_calls == []
        await shared.runtime.tick()
        assert shared.unit.is_active() is True and shared.unit.stop_calls == []
        status = await shared.status()
        assert status["state"] == "RESIDENT_IDLE"
        assert status["external_compute_count"] == 1

        # Thermal and idle policies still stop the shared resident worker.
        shared.observer.configure(temperature_c=85)
        await shared.runtime.tick()
        assert shared.unit.is_active() is False
        assert shared.unit.stop_calls == [15.0]
        assert (await shared.status())["state"] == "BLOCKED_THERMAL"
    finally:
        await strict.runtime.close()
        await shared.runtime.close()


async def test_shared_idle_unload_stops_only_managed_unit_with_external_present(
    tmp_path: Path,
) -> None:
    harness = await _harness(tmp_path, "shared", idle_seconds=60)
    try:
        harness.unit.add_pids(1111)
        harness.observer.configure(
            compute_pids=EXTERNAL_PIDS, free_mib=22266, temperature_c=32
        )
        plan = fake_plan(peak_vram_mib=1024)
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        assert (await harness.status())["state"] == "RESIDENT_IDLE"
        harness.advance(61)
        await harness.runtime.tick()
        assert harness.unit.is_active() is False
        assert harness.unit.stop_calls == [15.0]
        status = await harness.status()
        assert status["state"] == "IDLE"
        assert status["external_compute_count"] == 7
        assert harness.observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)
    finally:
        await harness.runtime.close()
