"""R02: a binding mismatch is rejected before any unit action or probe."""

from __future__ import annotations

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime.runtime import RuntimeService
from tests.core.test_managed_cold_start import (
    MODEL,
    UNIT,
    AudioStack,
    _audio_config,
    _model,
    _runtime_config,
    _submit,
    _terminal,
    audio_stack,
)
from tests.integration.support import OPERATOR

OTHER_UNIT = "creation-audio-other.service"
OTHER_DEVICE = "GPU-9999-fixture"
OTHER_ENDPOINT = "http://127.0.0.1:10"
REMOTE_ENDPOINT = "http://fixture-not-loopback.invalid:9"


def _non_loopback_config(tmp_path):
    """Config *and* adapter declare the same non-loopback endpoint (S02)."""

    config = _audio_config(tmp_path)
    config["profiles"]["mock"]["runtime"]["backends"][MODEL]["endpoint"] = REMOTE_ENDPOINT
    config["profiles"]["mock"]["backends"][MODEL]["base_url"] = REMOTE_ENDPOINT
    return config


def test_correct_binding_starts_runtime(tmp_path) -> None:
    with audio_stack(tmp_path) as (api, stack):
        assert stack.container.runtime_degraded is False
        assert stack.container.invalid_backends == frozenset()
        # Runtime.start ran and reclaimed the previously active unit.
        assert len(stack.unit.stop_calls) == 1
        assert stack.unit.start_calls == 0
        assert stack.unit.is_active() is False
        assert _model(api)["availability"] == "ready"


@pytest.mark.parametrize(
    "binding",
    [
        pytest.param({"unit": OTHER_UNIT}, id="unit"),
        pytest.param({"device_uuid": OTHER_DEVICE}, id="device-uuid"),
        pytest.param({"endpoint": OTHER_ENDPOINT}, id="endpoint"),
    ],
)
def test_binding_mismatch_never_touches_the_unit_or_backend(tmp_path, binding) -> None:
    config = _audio_config(tmp_path, runtime=_runtime_config(tmp_path, **binding))
    with audio_stack(tmp_path, config) as (api, stack):
        assert stack.container.runtime_degraded is True
        assert stack.container.invalid_backends == frozenset({MODEL})
        # No Runtime.start: no start, stop, reclaim or cgroup query.
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.upstream.requests == []

        backends = api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200
        item = next(
            entry for entry in backends.json()["items"] if entry["id"] == MODEL
        )
        assert item["health"] == "offline"
        # The invalid backend was not probed by the catalogue either.
        assert stack.upstream.requests == []

        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "invalid-binding")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []

        # The CPU control plane and a mock CPU job still work.
        assert api.get("/v1/projects", headers=OPERATOR).status_code == 200
        mock = _submit(
            api,
            "invalid-binding-cpu",
            model="mock-image",
            parameters={"prompt": "cpu still works"},
        )
        assert mock.status_code == 202, mock.text
        assert _terminal(api, mock.json()["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []


def test_matching_non_loopback_endpoint_makes_zero_requests_or_unit_actions(
    tmp_path,
) -> None:
    """S02: a matching non-loopback endpoint is still refused before any I/O."""

    with audio_stack(tmp_path, _non_loopback_config(tmp_path)) as (api, stack):
        assert stack.container.runtime_degraded is True
        assert stack.container.invalid_backends == frozenset({MODEL})

        # No Runtime.start: zero start/stop/reclaim/cgroup/state queries.
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.unit.cgroup_calls == 0
        assert stack.unit.is_active_calls == 0
        # Zero HTTP requests, including the catalogue's own probe.
        assert stack.upstream.requests == []

        backends = api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200, backends.text
        item = next(entry for entry in backends.json()["items"] if entry["id"] == MODEL)
        assert item["health"] == "offline"
        assert stack.upstream.requests == []

        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "non-loopback-endpoint")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.upstream.requests == []

        # The CPU control plane and a mock CPU job still work.
        assert api.get("/v1/projects", headers=OPERATOR).status_code == 200
        mock = _submit(
            api,
            "non-loopback-cpu",
            model="mock-image",
            parameters={"prompt": "cpu still works"},
        )
        assert mock.status_code == 202, mock.text
        assert _terminal(api, mock.json()["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.upstream.requests == []


def test_refresh_catalog_publishes_a_load_observation_without_any_io(tmp_path) -> None:
    """The G2 interface: no HTTP probe, no unit action, immediate public bound."""

    with audio_stack(tmp_path) as (api, stack):
        accepted = _submit(api, "catalog-refresh")
        assert accepted.status_code == 202, accepted.text
        assert _terminal(api, accepted.json()["id"])["state"] == "SUCCEEDED"

        # S06: the successful load already published the observed limit, so the
        # public catalogue is current before the explicit refresh.
        before = _model(api)["input_schema"]["properties"]["duration"]["maximum"]
        requests_before = len(stack.upstream.requests)
        starts_before = stack.unit.start_calls
        stops_before = list(stack.unit.stop_calls)

        stack.container.refresh_catalog()

        assert len(stack.upstream.requests) == requests_before
        assert stack.unit.start_calls == starts_before
        assert stack.unit.stop_calls == stops_before
        after = _model(api)["input_schema"]["properties"]["duration"]["maximum"]
        assert before == 3.0
        assert after == 3.0
        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert after == local["maximum"]


def test_runtime_fault_still_marks_degraded(tmp_path) -> None:
    """A valid binding whose Runtime.start fails keeps CPU work available."""

    class FailingRuntime(RuntimeService):
        async def start(self) -> None:
            raise RuntimeFault("INTERNAL", "fixture start failure")

    stack = AudioStack(tmp_path, _audio_config(tmp_path))
    stack.container.runtime = FailingRuntime(
        stack.container.settings.runtime,
        stack.container.adapters,
        units={UNIT: stack.unit},
        auto_monitor=False,
    )
    with stack.client() as api:
        assert stack.container.runtime_degraded is True
        # A refused start cannot own a worker: the GPU backend is not probed.
        assert stack.container.invalid_backends == frozenset({MODEL})
        assert stack.upstream.requests == []
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert api.get("/v1/projects", headers=OPERATOR).status_code == 200
