"""Status document: shape, contract validation and state reporting."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from studio.core.clock import parse_timestamp
from studio.runtime.units import FakeUnitController
from tests.runtime.conftest import (
    CONTRACTS,
    UNIT_NAME,
    fake_plan,
    make_harness,
    noop_emit,
    wait_until,
)


@pytest.fixture(scope="module")
def gpu_validator() -> Draft202012Validator:
    schema = json.loads((CONTRACTS / "schemas" / "types.json").read_text(encoding="utf-8"))
    selected = dict(schema)
    selected["$ref"] = "#/$defs/Gpu"
    return Draft202012Validator(selected, format_checker=FormatChecker())


def assert_gpu(document: object, validator: Draft202012Validator) -> None:
    errors = sorted(validator.iter_errors(document), key=str)
    assert not errors, [error.message for error in errors]


async def test_idle_status_matches_the_contract(tmp_path: Path, gpu_validator) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        document = await harness.status()
        assert_gpu(document, gpu_validator)

        assert document["state"] == "IDLE"
        assert document["simulated"] is True
        assert document["device_uuid"] == "GPU-0000-0000-0000-0000"
        assert document["total_mib"] == 24576
        assert document["free_mib"] == 24000
        assert document["temperature_c"] == 50
        assert document["external_compute_count"] == 0
        assert document["active_job_id"] is None
        assert document["reason"] is None
        parse_timestamp(str(document["observed_at"]))
    finally:
        await harness.runtime.close()


async def test_reserved_status_reports_the_active_job(tmp_path: Path, gpu_validator) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        gate = asyncio.Event()
        harness.adapter.run_gate = gate
        plan = fake_plan(
            job_id="7f1c2a44-8f2f-4a1b-9d3e-5c6b7a8b9c0d", fence="fence-status"
        )
        task = asyncio.create_task(harness.runtime.execute(plan, noop_emit))
        await wait_until(lambda: bool(harness.adapter.run_calls))

        document = await harness.status()
        assert_gpu(document, gpu_validator)
        assert document["state"] == "RESERVED"
        assert document["active_job_id"] == plan.job_id
        assert document["reason"] == "job in progress"

        gate.set()
        await task
        await harness.runtime.finish(plan.fence, keep_warm=True)
        document = await harness.status()
        assert_gpu(document, gpu_validator)
        assert document["state"] == "RESIDENT_IDLE"
        assert document["active_job_id"] is None
    finally:
        await harness.runtime.close()


async def test_offline_status_nulls_measurements(tmp_path: Path, gpu_validator) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.fail(5)
        for _ in range(3):
            document = await harness.status()

        assert_gpu(document, gpu_validator)
        assert document["state"] == "OFFLINE"
        assert document["total_mib"] is None
        assert document["free_mib"] is None
        assert document["temperature_c"] is None
        assert document["external_compute_count"] is None
        assert document["observed_at"] is None
        assert document["reason"] == "GPU observation unavailable"
    finally:
        await harness.runtime.close()


async def test_blocked_states_are_reported(tmp_path: Path, gpu_validator) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        harness.observer.add_compute_pid(555)
        document = await harness.status()
        assert_gpu(document, gpu_validator)
        assert document["state"] == "BLOCKED_EXTERNAL"
        assert document["external_compute_count"] == 1
        assert document["reason"] == "external GPU compute detected"

        harness.observer.configure(compute_pids=[], temperature_c=90)
        document = await harness.status()
        assert_gpu(document, gpu_validator)
        assert document["state"] == "BLOCKED_THERMAL"
        assert document["reason"] == "GPU temperature above limit"
    finally:
        await harness.runtime.close()


async def test_quarantined_status_is_reported(tmp_path: Path, gpu_validator) -> None:
    unit = FakeUnitController(UNIT_NAME, active=True)
    unit.stay_active_after_stop = True
    harness = make_harness(tmp_path, unit=unit)
    await harness.start()
    try:
        document = await harness.status()
        assert_gpu(document, gpu_validator)
        assert document["state"] == "QUARANTINED"
        assert document["reason"] == "managed worker could not be reclaimed"
    finally:
        await harness.runtime.close()


async def test_status_never_leaks_paths(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        document = await harness.status()
        assert document["state"] == "IDLE"
        assert "/" not in str(document["reason"] or "")

        harness.observer.add_compute_pid(1)
        document = await harness.status()
        assert str(tmp_path) not in json.dumps(document)
        assert "/" not in str(document["reason"] or "")
    finally:
        await harness.runtime.close()


async def test_audit_records_transitions_without_paths(tmp_path: Path) -> None:
    harness = await make_harness(tmp_path).start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        await harness.runtime.finish(plan.fence, keep_warm=True)
        harness.advance(61)
        await harness.tick()

        transitions = list(harness.runtime.audit)
        states = [transition.state for transition in transitions]
        assert states[0] == "IDLE"
        assert "RESERVED" in states
        assert "RESIDENT_IDLE" in states
        assert states[-1] == "IDLE"
        assert all("/" not in (transition.reason or "") for transition in transitions)
        assert all(str(tmp_path) not in str(transition.reason) for transition in transitions)
    finally:
        await harness.runtime.close()
