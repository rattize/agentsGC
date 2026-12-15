"""R01/R02: managed Stable Audio cold start and binding validation.

Every test drives the real Core + StableAudioAdapter + Runtime against a fake
dedicated unit and an ``httpx.MockTransport`` upstream.  No model weights, CUDA,
systemd or network are used: the transport only answers while the fake unit is
active, which is exactly the managed cold state the re-audit found unreachable.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.backends.test_stable_audio_http import (
    MODEL_REPO,
    MODEL_REVISION,
    TOKEN,
    Upstream,
)
from tests.integration.support import OPERATOR, base_config, write_config

UNIT = "creation-audio-fixture.service"
DEVICE = "GPU-0000-fixture"
ENDPOINT = "http://127.0.0.1:9"
MODEL = "stable-audio"


def _runtime_config(
    tmp_path: Path,
    *,
    unit: str = UNIT,
    device_uuid: str = DEVICE,
    endpoint: str = ENDPOINT,
    idle_seconds: float = 0,
) -> dict[str, Any]:
    return {
        "lock_path": str(tmp_path / "gpu.lock"),
        "device_uuid": DEVICE,
        "idle_seconds": idle_seconds,
        "units": {MODEL: unit},
        "backends": {
            MODEL: {
                "unit": unit,
                "device_uuid": device_uuid,
                "endpoint": endpoint,
            }
        },
    }


def _audio_config(
    tmp_path: Path,
    *,
    token: str | None = TOKEN,
    enabled: bool = True,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    token_file = tmp_path / "stable-audio.token"
    if token is not None:
        token_file.write_text(token, encoding="utf-8")
        token_file.chmod(0o600)
    config = base_config(runtime=runtime or _runtime_config(tmp_path))
    config["profiles"]["mock"]["backends"][MODEL] = {
        "type": "http",
        "enabled": enabled,
        "availability": "ready",
        "installation": "installed",
        "base_url": ENDPOINT,
        "unit": UNIT,
        "device_uuid": DEVICE,
        "token_file": str(token_file),
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "peak_vram_mib": 1024,
        "poll_interval_seconds": 0.001,
    }
    return config


class AudioStack:
    """One app with a real runtime, a fake unit and a model-free upstream."""

    def __init__(self, tmp_path: Path, config: dict[str, Any]) -> None:
        self.unit = FakeUnitController(UNIT, active=True)
        self.upstream = Upstream()
        self.upstream.health_max_duration = 3
        self.app = create_app(
            data_dir=tmp_path / "data",
            config_path=write_config(tmp_path / "studio.yaml", config),
            profile="mock",
        )
        self.container = self.app.state.container
        self.container.runtime = RuntimeService(
            self.container.settings.runtime,
            self.container.adapters,
            units={UNIT: self.unit},
            auto_monitor=False,
        )
        self.adapter = self.container.adapters[MODEL]
        asyncio.run(self.adapter.aclose())

        def transport(request: httpx.Request) -> httpx.Response:
            if not self.unit.is_active():
                # A stopped dedicated unit refuses connections; only Runtime
                # may start it.
                raise httpx.ConnectError("fixture unit is stopped", request=request)
            return self.upstream(request)

        self.adapter._client = httpx.AsyncClient(
            base_url=ENDPOINT,
            transport=httpx.MockTransport(transport),
            trust_env=False,
        )

    @contextmanager
    def client(self) -> Iterator[TestClient]:
        try:
            with TestClient(self.app) as api:
                yield api
        finally:
            asyncio.run(self.adapter.aclose())


@contextmanager
def audio_stack(tmp_path: Path, config: dict[str, Any] | None = None) -> Iterator[tuple[TestClient, AudioStack]]:
    stack = AudioStack(tmp_path, config or _audio_config(tmp_path))
    with stack.client() as api:
        yield api, stack


def _submit(
    api: TestClient,
    key: str,
    *,
    model: str = MODEL,
    parameters: dict[str, Any] | None = None,
):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": model, "version": "1"},
            "parameters": parameters or {"prompt": "managed cold start"},
        },
    )


def _terminal(api: TestClient, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        document = api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert document.status_code == 200, document.text
        body = document.json()
        if body["state"] in ("SUCCEEDED", "CANCELLED", "FAILED", "INTERRUPTED"):
            return body
        time.sleep(0.02)
    raise AssertionError("job did not settle")


def _model(api: TestClient) -> dict[str, Any]:
    response = api.get(f"/v1/models/{MODEL}/1", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()


def _paths(stack: AudioStack) -> list[str]:
    return [request.url.path for request in stack.upstream.requests]


def test_stopped_unit_is_a_valid_cold_state_and_job_succeeds(tmp_path) -> None:
    with audio_stack(tmp_path) as (api, stack):
        # Startup reclaim stopped the previously active unit: the intended
        # managed cold state.
        assert stack.unit.is_active() is False
        assert stack.unit.start_calls == 0

        model = _model(api)
        assert model["availability"] == "ready"
        # Catalogue reads never start the unit.
        assert stack.unit.start_calls == 0

        accepted = _submit(api, "cold-start-first")
        assert accepted.status_code == 202, accepted.text
        final = _terminal(api, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED"
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert stack.unit.is_active() is True

        # Authenticated health/revision/cache qualification happened before the
        # load request, which happened before generation.
        paths = _paths(stack)
        assert paths.count("/health") >= 1
        assert paths.count("/models") >= 1
        load = paths.index("/models/load")
        assert paths.index("/health") < load
        assert paths.index("/models") < load
        assert load < paths.index("/audio/generate")
        assert all(
            request.headers.get("authorization") == f"Bearer {TOKEN}"
            for request in stack.upstream.requests
        )

        # A WAV was published through the normal Core asset pipeline.
        content = api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content[:4] == b"RIFF"
        assert content.content[8:12] == b"WAVE"


def test_idle_then_second_job_cold_starts_again(tmp_path) -> None:
    with audio_stack(tmp_path) as (api, stack):
        first = _submit(api, "idle-first")
        assert first.status_code == 202, first.text
        assert _terminal(api, first.json()["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 1
        stops_after_first = len(stack.unit.stop_calls)

        # The configured idle window is zero, so the warm worker is released
        # before the next admission and the unit is cold again.
        second = _submit(api, "idle-second")
        assert second.status_code == 202, second.text
        final = _terminal(api, second.json()["id"])

        assert final["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 2
        assert len(stack.unit.stop_calls) > stops_after_first
        assert _paths(stack).count("/models/load") == 2


def test_recovered_service_refreshes_catalog_and_observed_bounds(tmp_path) -> None:
    with audio_stack(tmp_path) as (api, stack):
        assert _model(api)["availability"] == "ready"

        # Fixture service recovery, with no OS or network action.
        stack.unit.start()
        backends = api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200
        health = next(
            item["health"]
            for item in backends.json()["items"]
            if item["id"] == MODEL
        )
        assert health == "ok"

        # The registry applied the observed health *and* capability schema: a
        # later model read must not stay stale.
        current = _model(api)
        duration = current["input_schema"]["properties"]["duration"]
        assert current["availability"] == "ready"
        assert duration["maximum"] == 3.0
        assert duration["minimum"] <= duration["default"] <= duration["maximum"]

        accepted = _submit(api, "recovered-submit")
        assert accepted.status_code == 202, accepted.text
        assert _terminal(api, accepted.json()["id"])["state"] == "SUCCEEDED"

        # REST and the adapter declaration expose the same bound/default.
        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert local["maximum"] == duration["maximum"]
        assert local["default"] == duration["default"]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda upstream: upstream.models.clear(), id="empty-catalogue"),
        pytest.param(
            lambda upstream: upstream.models[0].update({"cached": False}),
            id="uncached",
        ),
        pytest.param(
            lambda upstream: upstream.models[0].update({"revision": "other-revision"}),
            id="revision-mismatch",
        ),
    ],
)
def test_genuinely_degraded_service_is_unavailable(tmp_path, mutate) -> None:
    with audio_stack(tmp_path) as (api, stack):
        mutate(stack.upstream)
        stack.unit.start()  # reachable, but not usable
        starts = stack.unit.start_calls
        api.get("/v1/backends", headers=OPERATOR)

        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "degraded-submit")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == starts


def test_missing_credentials_are_rejected_before_any_unit_action(tmp_path) -> None:
    with audio_stack(tmp_path, _audio_config(tmp_path, token=None)) as (api, stack):
        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "missing-credentials")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("   ", id="blank"),
        pytest.param("tökén-not-ascii-000000000000000000", id="non-ascii"),
        pytest.param("two words", id="whitespace"),
    ],
)
def test_malformed_credentials_are_rejected_before_any_unit_action(
    tmp_path, token
) -> None:
    with audio_stack(tmp_path, _audio_config(tmp_path, token=token)) as (api, stack):
        # The credential file cannot be read as a token, so the backend can
        # never be cold-started: reject before any unit action or request.
        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "malformed-credentials")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []


def test_disabled_backend_is_rejected_before_any_unit_action(tmp_path) -> None:
    with audio_stack(tmp_path, _audio_config(tmp_path, enabled=False)) as (api, stack):
        assert _model(api)["availability"] == "disabled"
        rejected = _submit(api, "disabled-backend")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0


def test_reachable_service_rejecting_the_token_is_unavailable(tmp_path) -> None:
    with audio_stack(
        tmp_path, _audio_config(tmp_path, token="wrong-fixture-token-000000000000000000")
    ) as (api, stack):
        # A reachable service rejects the token: the probe observes 401 and the
        # model becomes unhealthy instead of being cold-started.
        stack.unit.start()
        starts = stack.unit.start_calls
        api.get("/v1/backends", headers=OPERATOR)
        assert _model(api)["availability"] == "unhealthy"
        rejected = _submit(api, "invalid-credentials")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == starts


def test_catalogue_and_health_never_start_or_stop_the_unit(tmp_path) -> None:
    with audio_stack(tmp_path) as (api, stack):
        stops_after_startup = len(stack.unit.stop_calls)
        stack.adapter.describe()
        api.get("/v1/models", headers=OPERATOR).raise_for_status()
        api.get(f"/v1/models/{MODEL}/1", headers=OPERATOR).raise_for_status()
        api.get("/v1/backends", headers=OPERATOR).raise_for_status()
        api.get("/v1/backends", headers=OPERATOR).raise_for_status()

        assert stack.unit.start_calls == 0
        assert len(stack.unit.stop_calls) == stops_after_startup
