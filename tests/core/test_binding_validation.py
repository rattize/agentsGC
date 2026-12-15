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
        assert api.get("/v1/projects", headers=OPERATOR).status_code == 200
