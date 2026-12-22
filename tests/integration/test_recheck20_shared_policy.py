"""A16-D01 integration: strict and opt-in shared GPU policy through Core/REST."""

from __future__ import annotations

import time

from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.units import FakeUnitController
from tests.integration.recheck_support import (
    GPU_UNIT,
    GPU_IMAGE_MODELS,
    count_adapter_calls,
    gpu_stack,
)
from tests.integration.support import (
    OPERATOR,
    assert_contract,
    submit_ok,
    wait_job,
    wait_terminal,
)


EXTERNAL_PIDS = (9101, 9102, 9103, 9104, 9105, 9106, 9107)


def _wait_queued_reason(api, job_id: str, reason: str, *, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] == "QUEUED" and last["wait_reason"] == reason:
            return last
        if last["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
            break
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not wait on {reason}; last={last}")


def _observer():
    observer = FakeGpuObserver(total_mib=24576, free_mib=22266, temperature_c=32)
    observer.configure(compute_pids=EXTERNAL_PIDS)
    return observer


def test_strict_policy_blocks_identical_seven_contexts_and_shared_publishes(tmp_path):
    strict_unit = FakeUnitController(GPU_UNIT, pids=(1111,))
    with gpu_stack(
        tmp_path / "strict",
        unit=strict_unit,
        observer=_observer(),
        external_compute_policy="strict",
    ) as strict:
        strict_unit.stop_calls.clear()
        status = strict.api.get("/v1/gpu", headers=OPERATOR)
        assert status.status_code == 200
        assert_contract("Gpu", status.json())
        assert status.json()["state"] == "BLOCKED_EXTERNAL"
        assert status.json()["external_compute_count"] == 7
        accepted = submit_ok(strict.api, OPERATOR, "shared-strict-blocked")
        waiting = _wait_queued_reason(strict.api, accepted["id"], "gpu_external")
        assert waiting["artifact_ids"] == []
        assert strict_unit.start_calls == 0
        strict.api.post(f"/v1/jobs/{accepted['id']}/cancel", headers=OPERATOR)
        assert wait_job(strict.api, OPERATOR, accepted["id"], ("CANCELLED",))["state"] == (
            "CANCELLED"
        )

    shared_unit = FakeUnitController(GPU_UNIT, pids=(1111,))
    observer = _observer()
    with gpu_stack(
        tmp_path / "shared",
        unit=shared_unit,
        observer=observer,
        external_compute_policy="shared",
    ) as shared:
        shared_unit.stop_calls.clear()
        shared_unit.add_pids(1111)
        counts = count_adapter_calls(shared.adapter)
        status = shared.api.get("/v1/gpu", headers=OPERATOR)
        assert status.status_code == 200
        assert_contract("Gpu", status.json())
        assert status.json()["state"] == "IDLE"
        assert status.json()["external_compute_count"] == 7
        assert status.json()["reason"] is None

        accepted = submit_ok(shared.api, OPERATOR, "shared-desktop-job")
        final = wait_terminal(shared.api, OPERATOR, accepted["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert shared_unit.start_calls == 1
        assert counts == {"load": 1, "run": 1}

        resident = shared.api.get("/v1/gpu", headers=OPERATOR)
        assert resident.status_code == 200
        assert_contract("Gpu", resident.json())
        assert resident.json()["state"] == "RESIDENT_IDLE"
        assert resident.json()["external_compute_count"] == 7
        assert resident.json()["reason"] == "worker kept warm"
        assert shared_unit.stop_calls == []
        assert observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)
    assert observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)


def test_shared_core_requeues_gpu_memory_after_admit_when_external_allocates(tmp_path):
    unit = FakeUnitController(GPU_UNIT, pids=(1111,))
    observer = _observer()
    with gpu_stack(
        tmp_path,
        unit=unit,
        observer=observer,
        models=GPU_IMAGE_MODELS,
        external_compute_policy="shared",
    ) as stack:
        unit.stop_calls.clear()
        unit.add_pids(1111)
        counts = count_adapter_calls(stack.adapter)
        original_admit = stack.runtime.admit
        collapsed = {"done": False}

        async def admit(plan):
            reason = await original_admit(plan)
            if reason is None and not collapsed["done"]:
                collapsed["done"] = True
                # An external workload grabs memory between admit and execute;
                # peak 1024 + headroom 1024 no longer fits in 2047.
                stack.observer.configure(free_mib=2047)
            return reason

        stack.runtime.admit = admit
        accepted = submit_ok(stack.api, OPERATOR, "shared-app-recheck")
        waiting = _wait_queued_reason(stack.api, accepted["id"], "gpu_memory")
        assert collapsed["done"] is True
        assert waiting["artifact_ids"] == []
        assert unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}
        assert observer.samples[-1].compute_pids == frozenset(EXTERNAL_PIDS)
        stack.api.post(f"/v1/jobs/{accepted['id']}/cancel", headers=OPERATOR)
        assert wait_job(stack.api, OPERATOR, accepted["id"], ("CANCELLED",))["state"] == (
            "CANCELLED"
        )
