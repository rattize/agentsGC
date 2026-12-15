"""S06: a successful load publishes its observed capability immediately.

The re-audit found that a cold load recorded the service's real duration
maximum in the adapter while REST/MCP kept advertising the startup value until
a diagnostic ``GET /v1/backends``.  These regressions drive the real Core,
``RuntimeService``, ``StableAudioAdapter`` and object store against a fake
dedicated unit and an ``httpx.MockTransport`` upstream: no model weights, CUDA,
systemd or network.
"""

from __future__ import annotations

import asyncio
import json

from studio.contracts.runtime import RuntimeFault
from tests.backends.test_stable_audio_readiness import (
    MANAGED_MODEL,
    managed_audio_stack,
)
from tests.core.fakes import FakeAdapter, FakeRuntime, core_app, model_document
from tests.integration.support import OPERATOR, submit_ok, wait_terminal

MODEL_PATH = f"/v1/models/{MANAGED_MODEL}/1"


def _duration(api) -> dict:
    response = api.get(MODEL_PATH, headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()["input_schema"]["properties"]["duration"]


def _audio_submit(api, key: str, duration: float):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": MANAGED_MODEL, "version": "1"},
            "parameters": {"prompt": "capability refresh", "duration": duration},
        },
    )


def test_successful_load_publishes_the_observed_maximum_without_a_diagnostic_get(
    tmp_path,
) -> None:
    with managed_audio_stack(tmp_path, readiness_seconds=1.0) as stack:
        api = stack.api
        # The startup catalogue advertises the configured/contract bound.
        before = _duration(api)
        assert before["maximum"] == 30.0
        assert before["minimum"] <= before["default"] <= before["maximum"]

        # A diagnostic ``GET /v1/backends`` must not be required: fail loudly if
        # anything refreshes through the health probe path.
        probes = {"count": 0}
        original = stack.container.refresh_availability

        async def counting_refresh():
            probes["count"] += 1
            return await original()

        stack.container.refresh_availability = counting_refresh

        accepted = _audio_submit(api, "capability-first", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(api, OPERATOR, accepted.json()["id"])
        assert final["state"] == "SUCCEEDED"
        assert final["artifact_ids"]

        # The observed 3 s maximum (and a default inside it) is published as
        # soon as the load succeeded, without any diagnostic backend read.
        after = _duration(api)
        assert after["maximum"] == 3.0
        assert after["default"] == 3.0
        assert after["minimum"] <= after["default"] <= after["maximum"]
        assert probes["count"] == 0

        # REST, submit and the adapter declaration agree.
        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert local["maximum"] == after["maximum"]
        assert local["default"] == after["default"]

        # A request above the advertised maximum is rejected at submit time
        # instead of being silently clamped by the adapter.
        generates_before = len(stack.upstream.generate_requests)
        oversized = _audio_submit(api, "capability-oversized", 4)
        assert oversized.status_code == 422, oversized.text
        assert oversized.json()["code"] == "INVALID_INPUT"
        assert len(stack.upstream.generate_requests) == generates_before
        assert [
            request.url.path for request in stack.upstream.requests
        ].count("/audio/generate") == 1

        # The advertised maximum is still usable end to end.
        at_limit = _audio_submit(api, "capability-at-limit", 3)
        assert at_limit.status_code == 202, at_limit.text
        assert wait_terminal(api, OPERATOR, at_limit.json()["id"])["state"] == "SUCCEEDED"
        sent = [
            json.loads(request.content)["duration"]
            for request in stack.upstream.generate_requests
            if request.url.path == "/audio/generate"
        ]
        assert sent == [1.0, 3.0]


def test_a_cpu_job_does_not_downgrade_an_unrelated_backend(tmp_path) -> None:
    """The refresh after any execution must keep the mock catalogue healthy."""

    with managed_audio_stack(tmp_path) as stack:
        api = stack.api
        first = submit_ok(api, OPERATOR, "capability-mock-first")
        assert wait_terminal(api, OPERATOR, first["id"])["state"] == "SUCCEEDED"

        model = api.get("/v1/models/mock-image/1", headers=OPERATOR)
        assert model.status_code == 200
        assert model.json()["availability"] == "ready"

        # A later submit is still accepted: the fallback refresh preserved the
        # backend health recorded by Core instead of inventing "offline".
        second = submit_ok(api, OPERATOR, "capability-mock-second")
        assert wait_terminal(api, OPERATOR, second["id"])["state"] == "SUCCEEDED"


def test_capability_refresh_is_registry_only(tmp_path) -> None:
    """The refresh performs no HTTP and no unit action."""

    with managed_audio_stack(tmp_path) as stack:
        accepted = _audio_submit(stack.api, "capability-registry-only", 1)
        assert accepted.status_code == 202, accepted.text
        assert wait_terminal(stack.api, OPERATOR, accepted.json()["id"])["state"] == "SUCCEEDED"

        requests_after_job = len(stack.upstream.requests)
        starts_after_job = stack.unit.start_calls
        stops_after_job = len(stack.unit.stop_calls)

        # The catalogue reads use the registry snapshot only.
        _duration(stack.api)
        stack.api.get("/v1/models", headers=OPERATOR).raise_for_status()
        assert len(stack.upstream.requests) == requests_after_job
        assert stack.unit.start_calls == starts_after_job
        assert len(stack.unit.stop_calls) == stops_after_job


class _ObservedCapabilityAdapter(FakeAdapter):
    """A CPU adapter that only advertises 3 s after a load observed it."""

    def __init__(self) -> None:
        super().__init__()
        self.maximum = 30.0
        self.loads = 0
        self.health_calls = 0

    def describe(self):
        return (
            model_document(
                "fake-audio",
                "audio",
                ["wav"],
                lane="cpu",
                input_schema={
                    "type": "object",
                    "properties": {
                        "prompt": {"type": "string"},
                        "duration": {
                            "type": "number",
                            "minimum": 0.1,
                            "default": self.maximum,
                            "maximum": self.maximum,
                        },
                    },
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
            ),
        )

    async def health(self) -> str:
        self.health_calls += 1
        return "ok"

    async def load(self, plan) -> None:
        self.loads += 1
        # The service answered the qualification probe with a 3 s maximum.
        self.maximum = 3.0


class _LoadThenFailRuntime(FakeRuntime):
    """Loads successfully, then fails the first generate (T04)."""

    def __init__(self, adapter: _ObservedCapabilityAdapter) -> None:
        super().__init__()
        self.adapter = adapter
        self.starts = 0

    async def start(self) -> None:
        self.starts += 1
        await super().start()

    async def execute(self, plan, emit):
        await self.adapter.load(plan)
        raise RuntimeFault("UPSTREAM_ERROR", "the upstream generation failed")


def _drive(container) -> None:
    async def run() -> None:
        await container.dispatcher.tick()
        await container.dispatcher.drain()

    asyncio.run(run())


def test_a_failed_generate_still_publishes_the_observed_maximum(tmp_path) -> None:
    """A qualified load's capability is independent of the generate outcome."""
    adapter = _ObservedCapabilityAdapter()
    runtime = _LoadThenFailRuntime(adapter)
    with core_app(tmp_path, runtime=runtime, adapter=adapter) as (client, container):
        before = client.get("/v1/models/fake-audio/1", headers=OPERATOR)
        assert before.status_code == 200, before.text
        assert before.json()["input_schema"]["properties"]["duration"]["maximum"] == 30.0

        accepted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "capability-failed-generate"},
            json={
                "project_id": "demo",
                "model": {"id": "fake-audio", "version": "1"},
                "parameters": {"prompt": "fails after load", "duration": 1},
            },
        )
        assert accepted.status_code == 202, accepted.text
        _drive(container)

        final = client.get(f"/v1/jobs/{accepted.json()['id']}", headers=OPERATOR).json()
        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "UPSTREAM_ERROR"
        assert adapter.loads == 1

        # The observed maximum reached REST even though the generate failed.
        after = client.get("/v1/models/fake-audio/1", headers=OPERATOR)
        assert after.status_code == 200, after.text
        duration = after.json()["input_schema"]["properties"]["duration"]
        assert duration["maximum"] == 3.0
        assert duration["default"] == 3.0
        declared = adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert declared["maximum"] == duration["maximum"]

        # No extra probe, unit action or start was needed to publish it.
        assert adapter.health_calls == 1
        assert runtime.starts == 1

        # A request above the observed maximum is rejected at submit.
        oversized = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "capability-failed-oversized"},
            json={
                "project_id": "demo",
                "model": {"id": "fake-audio", "version": "1"},
                "parameters": {"prompt": "too long", "duration": 4},
            },
        )
        assert oversized.status_code == 422, oversized.text
        assert oversized.json()["code"] == "INVALID_INPUT"
        assert adapter.loads == 1
