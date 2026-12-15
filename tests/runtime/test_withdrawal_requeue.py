"""S07: a missing sample before any side effect is a requeue, not a failure.

These tests drive the real application: the Core dispatcher, the real
``RuntimeService`` and the mock adapter, with a fake managed unit and a fake
NVML observer.  A sample is removed exactly between ``admit`` and ``execute``,
which is the window the re-audit found: nothing must be started, loaded or run,
the job returns to ``QUEUED`` with ``gpu_offline`` and it either succeeds after
recovery or reaches ``RESOURCE_WAIT_EXPIRED`` at the existing GPU wait deadline.
"""

from __future__ import annotations

import time

from tests.integration.recheck_support import count_adapter_calls, gpu_stack
from tests.integration.support import OPERATOR, submit_ok, wait_terminal


def _wait_queued(api, job_id: str, reason: str, *, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        response = api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] == "QUEUED" and last["wait_reason"] == reason:
            return last
        if last["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
            break
        time.sleep(0.005)
    raise AssertionError(f"job {job_id} did not wait on {reason}; last={last}")


def test_one_missing_sample_requeues_and_then_succeeds(tmp_path) -> None:
    with gpu_stack(tmp_path) as stack:
        counts = count_adapter_calls(stack.adapter)
        fired = {"value": False}

        async def after_admit(_claim, _plan):
            # The GPU sample disappears exactly once, after admission.
            if not fired["value"]:
                fired["value"] = True
                stack.observer.fail(1)

        stack.container.dispatcher._after_admit = after_admit
        accepted = submit_ok(stack.api, OPERATOR, "s07-one-lost-sample")
        waiting = _wait_queued(stack.api, accepted["id"], "gpu_offline")

        assert fired["value"] is True
        # Nothing was started, loaded or run during the missing window.
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}
        assert waiting["artifact_ids"] == []

        final = wait_terminal(stack.api, OPERATOR, accepted["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert counts == {"load": 1, "run": 1}


def test_persistent_missing_sample_expires_the_gpu_wait(tmp_path) -> None:
    with gpu_stack(tmp_path, limits={"gpu_wait_seconds": 3}) as stack:
        counts = count_adapter_calls(stack.adapter)

        async def after_admit(_claim, _plan):
            # The observation never recovers: every attempt is withdrawn.
            stack.observer.fail(1)

        stack.container.dispatcher._after_admit = after_admit
        accepted = submit_ok(stack.api, OPERATOR, "s07-persistent-outage")
        waiting = _wait_queued(stack.api, accepted["id"], "gpu_offline")

        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}
        assert waiting["artifact_ids"] == []

        final = wait_terminal(stack.api, OPERATOR, accepted["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "RESOURCE_WAIT_EXPIRED"
        assert final["artifact_ids"] == []
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}
