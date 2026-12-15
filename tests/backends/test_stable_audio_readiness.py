"""S01: bounded, cancellable HTTP readiness after a managed unit start.

``systemctl start`` returning does not mean the HTTP listener accepts
connections.  These regressions drive the real ``StableAudioAdapter`` through
``httpx.MockTransport`` (no sockets, CUDA or model weights) and cover the
delayed listener, the persistent refusal, credentials, the claim deadline, a
cancellation during the window and the "never retry the generation POST" rule.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.contracts.runtime import RuntimeFault
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.backends.conftest import run_plan
from tests.backends.test_stable_audio_http import (
    MODEL_REPO,
    MODEL_REVISION,
    TOKEN,
    Upstream,
    make_adapter,
    stable_plan,
)
from tests.integration.support import OPERATOR, base_config, wait_terminal, write_config

MANAGED_UNIT = "creation-audio-fixture.service"
MANAGED_DEVICE = "GPU-0000-fixture"
MANAGED_ENDPOINT = "http://127.0.0.1:9"
MANAGED_MODEL = "stable-audio"


class RefusingListener:
    """Wrap an ``Upstream`` and refuse the first N ``/health`` probes.

    A refused request raises before the upstream sees it, exactly like a
    connection to a listener that has not started accepting yet.
    """

    def __init__(
        self,
        upstream: Upstream,
        *,
        refusals: int | None = None,
        path: str = "/health",
    ) -> None:
        self.upstream = upstream
        self.refusals = refusals
        self.path = path
        self.attempts = 0
        self.first_attempt = asyncio.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == self.path and (
            self.refusals is None or self.attempts < self.refusals
        ):
            self.attempts += 1
            self.first_attempt.set()
            raise httpx.ConnectError("fixture listener is still starting", request=request)
        return self.upstream(request)


def _arm(adapter, listener: RefusingListener) -> None:
    """Install the refusing handler on the adapter's ``MockTransport``."""

    client = adapter.client
    assert client is not None
    transport = client._transport
    assert isinstance(transport, httpx.MockTransport)
    transport.handler = listener


def _paths(upstream: Upstream) -> list[str]:
    return [request.url.path for request in upstream.requests]


async def test_delayed_listener_starts_loads_and_generates_once(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=2)
    listener = RefusingListener(upstream, refusals=1)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        await adapter.load(plan)
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()

    # The refusal was transient: exactly one retry, then one load POST.
    assert listener.attempts == 1
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 1
    assert _paths(upstream).count("/models/load") == 1
    assert len(upstream.generate_requests) == 1
    assert [item.format for item in result.artifacts] == ["wav", "ogg"]
    assert (plan.staging / "audio.wav").read_bytes() == upstream.wav
    assert adapter.last_health is not None
    assert adapter.last_health["status"] == "ok"


async def test_persistent_refusal_is_model_unavailable_without_load_or_generate(
    tmp_path,
) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.05)
    listener = RefusingListener(upstream, refusals=None)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    # Bounded: it never waits out the production default or the whole deadline.
    assert elapsed < 2.0
    assert listener.attempts >= 1
    assert _paths(upstream) == []
    assert upstream.generate_requests == []
    assert adapter.last_health is not None
    assert adapter.last_health["status"] == "offline"


async def test_readiness_is_bounded_by_the_claim_deadline(tmp_path) -> None:
    upstream = Upstream()
    # A generous configured window, but the claim only allows one second and the
    # safety margin consumes it: the wait must collapse to a single probe.
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    listener = RefusingListener(upstream, refusals=None)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=1)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert elapsed < 0.5
    assert listener.attempts == 1
    assert _paths(upstream) == []


async def test_rejected_credentials_fail_immediately_without_retry(tmp_path) -> None:
    # The adapter holds the fixture token; the service expects another one, so
    # every probe is an explicit 401.
    upstream = Upstream(token="a-different-service-token-000000000001")
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert elapsed < 1.0
    # One probe pair, no retry, no load and no generation.
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 1
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []


async def test_missing_credentials_fail_before_any_probe(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(
        tmp_path,
        upstream,
        readiness_seconds=5,
        token_file=str(tmp_path / "does-not-exist.token"),
    )
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert upstream.requests == []


async def test_degraded_service_is_decided_by_the_first_probe(tmp_path) -> None:
    upstream = Upstream()
    upstream.models = []  # reachable, but the catalogue is empty
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    # Degraded is a readiness decision, not a transient refusal: no retry loop.
    assert elapsed < 1.0
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 1
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []


async def test_cancellation_during_readiness_stops_cleanly(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    listener = RefusingListener(upstream, refusals=None)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    task = asyncio.create_task(adapter.load(plan))
    try:
        await asyncio.wait_for(listener.first_attempt.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        if not task.done():
            task.cancel()
        await adapter.aclose()

    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []


async def test_lost_generate_ack_after_delayed_readiness_is_one_post(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_error = httpx.ReadError("connection lost")
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=2)
    listener = RefusingListener(upstream, refusals=1)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        await adapter.load(plan)
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_UNKNOWN"
    assert listener.attempts == 1
    assert _paths(upstream).count("/models/load") == 1
    # The uncertain acknowledgement is never retried.
    assert len(upstream.generate_requests) == 1


def test_readiness_defaults_to_five_seconds(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=None)
    try:
        assert adapter.readiness_seconds == 5.0
    finally:
        asyncio.run(adapter.aclose())


def test_readiness_zero_is_honoured(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0)
    try:
        assert adapter.readiness_seconds == 0.0
    finally:
        asyncio.run(adapter.aclose())


async def test_token_never_appears_in_a_readiness_failure(tmp_path, caplog) -> None:
    upstream = Upstream(token="a-different-service-token-000000000001")
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()

    assert TOKEN not in str(caught.value)
    assert TOKEN not in caught.value.public_message
    assert TOKEN not in caplog.text


# -- real Core + Runtime + adapter, fake unit and MockTransport --------------
@dataclass
class ManagedAudio:
    """One application with the real runtime, a fake unit and a fake service."""

    api: TestClient
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    upstream: Upstream
    adapter: Any
    refusals: dict[str, Any]


def _managed_config(tmp_path: Path, *, readiness_seconds: float) -> dict[str, Any]:
    token_file = tmp_path / "stable-audio.token"
    token_file.write_text(TOKEN, encoding="utf-8")
    token_file.chmod(0o600)
    runtime = {
        "lock_path": str(tmp_path / "gpu.lock"),
        "device_uuid": MANAGED_DEVICE,
        "idle_seconds": 0,
        "units": {MANAGED_MODEL: MANAGED_UNIT},
        "backends": {
            MANAGED_MODEL: {
                "unit": MANAGED_UNIT,
                "device_uuid": MANAGED_DEVICE,
                "endpoint": MANAGED_ENDPOINT,
            }
        },
    }
    config = base_config(runtime=runtime)
    config["profiles"]["mock"]["backends"][MANAGED_MODEL] = {
        "type": "http",
        "enabled": True,
        "availability": "ready",
        "installation": "installed",
        "base_url": MANAGED_ENDPOINT,
        "unit": MANAGED_UNIT,
        "device_uuid": MANAGED_DEVICE,
        "token_file": str(token_file),
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "peak_vram_mib": 1024,
        "poll_interval_seconds": 0.001,
        "readiness_seconds": readiness_seconds,
    }
    return config


@contextmanager
def managed_audio_stack(
    tmp_path: Path,
    *,
    readiness_seconds: float = 1.0,
) -> Iterator[ManagedAudio]:
    """Real Core/Runtime/adapter with a fake dedicated unit and upstream.

    The transport only answers while the fake unit is active.  ``refusals`` is
    armed by the test *after* the ASGI lifespan (whose startup probe runs
    against the intentionally stopped unit), so a test can simulate a listener
    that is not accepting yet even though ``systemctl start`` returned.
    """

    unit = FakeUnitController(MANAGED_UNIT, active=True)
    upstream = Upstream()
    upstream.health_max_duration = 3
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(
            tmp_path / "studio.yaml",
            _managed_config(tmp_path, readiness_seconds=readiness_seconds),
        ),
        profile="mock",
    )
    container = app.state.container
    container.runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        units={MANAGED_UNIT: unit},
        auto_monitor=False,
    )
    adapter = container.adapters[MANAGED_MODEL]
    asyncio.run(adapter.aclose())
    refusals: dict[str, Any] = {"armed": False, "remaining": 0}

    def transport(request: httpx.Request) -> httpx.Response:
        if not unit.is_active():
            # A stopped dedicated unit refuses connections; only Runtime may
            # start it.
            raise httpx.ConnectError("fixture unit is stopped", request=request)
        if (
            refusals["armed"]
            and refusals["remaining"] > 0
            and request.url.path == "/health"
        ):
            refusals["remaining"] -= 1
            raise httpx.ConnectError("fixture listener is still starting", request=request)
        return upstream(request)

    adapter._client = httpx.AsyncClient(
        base_url=MANAGED_ENDPOINT,
        transport=httpx.MockTransport(transport),
        trust_env=False,
    )
    try:
        with TestClient(app) as api:
            yield ManagedAudio(
                api=api,
                container=container,
                runtime=container.runtime,
                unit=unit,
                upstream=upstream,
                adapter=adapter,
                refusals=refusals,
            )
    finally:
        asyncio.run(adapter.aclose())


def _submit(api: TestClient, key: str, duration: float):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": MANAGED_MODEL, "version": "1"},
            "parameters": {"prompt": "managed readiness fixture", "duration": duration},
        },
    )


def test_cold_start_with_a_delayed_listener_generates_once(tmp_path) -> None:
    with managed_audio_stack(tmp_path, readiness_seconds=1.0) as stack:
        assert stack.unit.start_calls == 0
        stack.refusals.update(armed=True, remaining=1)

        accepted = _submit(stack.api, "readiness-delayed", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED"
        assert final["artifact_ids"]
        # Exactly one unit start, one load POST and one generation POST; the
        # transient refusal only delayed the readiness probe.
        assert stack.unit.start_calls == 1
        assert stack.refusals["remaining"] == 0
        assert _paths(stack.upstream).count("/models/load") == 1
        assert _paths(stack.upstream).count("/audio/generate") == 1
        content = stack.api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content[:4] == b"RIFF"


def test_persistent_refusal_fails_without_generating_and_reclaims_the_worker(
    tmp_path,
) -> None:
    with managed_audio_stack(tmp_path, readiness_seconds=0.1) as stack:
        # The unit starts, but its listener never answers inside the window.
        stack.refusals.update(armed=True, remaining=10_000)

        accepted = _submit(stack.api, "readiness-persistent", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 1
        # Runtime reclaimed the owned worker and stopped the dedicated unit.
        assert stack.unit.is_active() is False
        assert stack.unit.stop_calls
        assert "/models/load" not in _paths(stack.upstream)
        assert _paths(stack.upstream).count("/audio/generate") == 0
