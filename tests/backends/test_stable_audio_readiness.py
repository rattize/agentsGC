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
from tests.backends.conftest import parse_wav, run_plan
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
    # One health probe, no retry, no catalogue request, no load and no
    # generation: the explicit 401 is preserved and `/models` is never sent
    # after a non-200 health answer.
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 0
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    assert adapter.last_health is not None
    assert adapter.last_health["health_code"] == 401
    assert adapter.last_health["status"] == "degraded"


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


# -- T03: one monotonic deadline governs every GET and the load decision -----
class DelayedListener:
    """Wrap an ``Upstream`` and delay one path past (or inside) the window."""

    def __init__(
        self,
        upstream: Upstream,
        *,
        path: str = "/health",
        delay: float = 0.15,
    ) -> None:
        self.upstream = upstream
        self.path = path
        self.delay = delay
        self.hits = 0
        self.first_hit = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == self.path:
            self.hits += 1
            self.first_hit.set()
            await asyncio.sleep(self.delay)
        return self.upstream(request)


async def test_slow_health_crossing_the_window_never_loads_or_generates(
    tmp_path,
) -> None:
    """A ``/health`` answer after the window is not accepted and stops the probe."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.05)
    listener = DelayedListener(upstream, path="/health", delay=0.15)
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
    # The GET was issued once and cancelled at the window: no second GET, no
    # load, and the upstream handler never saw a completed exchange.
    assert elapsed >= 0.04
    assert elapsed < 1.0
    assert listener.hits == 1
    assert _paths(upstream) == []
    assert "/models" not in _paths(upstream)
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["expired"] is True
    assert snapshot["status"] == "degraded"
    assert snapshot["qualified"] is False
    # The body never completed, so this probe observed no value; the previous
    # (unqualified) configured bound stays in force.
    assert snapshot["max_duration"] is None
    duration = adapter.describe()[0]["input_schema"]["properties"]["duration"]
    assert duration["maximum"] == 30.0


async def test_slow_models_crossing_the_window_never_loads_or_generates(
    tmp_path,
) -> None:
    """A catalogue answer after the window is a late response, not readiness."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.05)
    listener = DelayedListener(upstream, path="/models", delay=0.15)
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
    assert elapsed >= 0.04
    assert elapsed < 1.0
    # The catalogue GET was issued once and cancelled at the window; the
    # upstream handler never saw it complete.
    assert listener.hits == 1
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 0
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["expired"] is True
    assert snapshot["status"] == "degraded"


async def test_success_just_inside_the_window_loads_and_generates_once(
    tmp_path,
) -> None:
    """A probe that answers inside the window loads once and produces a WAV."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.5)
    listener = DelayedListener(upstream, path="/health", delay=0.1)
    _arm(adapter, listener)
    plan = stable_plan(
        tmp_path, timeout_seconds=5, parameters={"duration": 1, "ogg": False}
    )
    try:
        await adapter.load(plan)
        assert adapter.qualified is True
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()

    assert listener.hits == 1
    assert _paths(upstream).count("/models/load") == 1
    assert len(upstream.generate_requests) == 1
    wav = (plan.staging / "audio.wav").read_bytes()
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert parse_wav(wav)["duration"] > 0
    assert [item.format for item in result.artifacts] == ["wav"]
    # A successful load qualifies the observed bound for describe().
    duration = adapter.describe()[0]["input_schema"]["properties"]["duration"]
    assert duration["maximum"] == 3.0
    assert duration["default"] == 3.0
    assert adapter.last_health is not None
    assert adapter.last_health["qualified"] is True


async def test_health_401_then_catalogue_disconnect_keeps_the_status(
    tmp_path,
) -> None:
    """The explicit 401 is preserved: no ``/models``, no retry, no load."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.2)
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(401, json={"detail": "unauthorized"})
        if request.url.path == "/models":
            raise httpx.ConnectError("catalogue disconnect", request=request)
        return upstream(request)

    _arm(adapter, handler)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert caught.value.public_message == "The audio service rejected the credentials"
    assert elapsed < 1.0
    assert paths == ["/health"]
    assert upstream.generate_requests == []
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["health_code"] == 401
    assert snapshot["models_code"] is None
    assert snapshot["status"] == "degraded"


async def test_read_timeout_during_readiness_is_not_retried(tmp_path) -> None:
    """A read timeout is a decision, not a retryable startup refusal."""

    upstream = Upstream()
    upstream.health_error = httpx.ReadTimeout("health timed out")
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.5)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = time.monotonic() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert elapsed < 0.5
    assert _paths(upstream).count("/health") == 1
    assert "/models" not in _paths(upstream)
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    assert adapter.last_health is not None
    assert adapter.last_health["status"] == "offline"
    assert adapter.last_health["health_code"] is None


async def test_cancellation_during_a_slow_health_response_stops_cleanly(
    tmp_path,
) -> None:
    """Cancelling while a readiness GET is in flight never reaches load."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=5)
    listener = DelayedListener(upstream, path="/health", delay=0.5)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    task = asyncio.create_task(adapter.load(plan))
    try:
        await asyncio.wait_for(listener.first_hit.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
    finally:
        if not task.done():
            task.cancel()
        await adapter.aclose()

    assert listener.hits == 1
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []


async def test_zero_window_performs_exactly_one_probe_and_never_loads(
    tmp_path,
) -> None:
    """Documented zero-window rule: one probe, no retry, no load after it."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0)
    listener = RefusingListener(upstream, refusals=1)
    _arm(adapter, listener)
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert listener.attempts == 1
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []


def _install_delay(stack: ManagedAudio, path: str, delay: float) -> None:
    """Delay one path while the fake unit is active (startup probe stays fast)."""

    client = stack.adapter.client
    assert client is not None
    transport = client._transport
    respond = transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if stack.unit.is_active() and request.url.path == path:
            time.sleep(delay)
        return respond(request)

    transport.handler = handler


def test_managed_slow_health_crossing_the_window_never_loads(tmp_path) -> None:
    """Audit T03: a 50 ms window with a 150 ms ``/health`` must not load."""

    with managed_audio_stack(tmp_path, readiness_seconds=0.05) as stack:
        _install_delay(stack, "/health", 0.15)
        accepted = _submit(stack.api, "readiness-slow-health", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 1
        assert _paths(stack.upstream).count("/models/load") == 0
        assert _paths(stack.upstream).count("/audio/generate") == 0


def test_managed_slow_models_crossing_the_window_never_loads(tmp_path) -> None:
    with managed_audio_stack(tmp_path, readiness_seconds=0.05) as stack:
        _install_delay(stack, "/models", 0.15)
        accepted = _submit(stack.api, "readiness-slow-models", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert _paths(stack.upstream).count("/health") == 1
        assert _paths(stack.upstream).count("/models") == 1
        assert _paths(stack.upstream).count("/models/load") == 0
        assert _paths(stack.upstream).count("/audio/generate") == 0


def test_managed_success_inside_the_window_generates_once(tmp_path) -> None:
    with managed_audio_stack(tmp_path, readiness_seconds=0.5) as stack:
        _install_delay(stack, "/health", 0.1)
        accepted = _submit(stack.api, "readiness-inside-window", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED"
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert _paths(stack.upstream).count("/models/load") == 1
        assert _paths(stack.upstream).count("/audio/generate") == 1
        content = stack.api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content[:4] == b"RIFF"


def test_managed_401_then_catalogue_disconnect_is_one_health_no_load(
    tmp_path,
) -> None:
    """Audit T03: the 401 must not be lost and neither GET is retried."""

    with managed_audio_stack(tmp_path, readiness_seconds=0.2) as stack:
        client = stack.adapter.client
        assert client is not None
        transport = client._transport
        respond = transport.handler
        paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if not stack.unit.is_active():
                return respond(request)
            paths.append(request.url.path)
            if request.url.path == "/health":
                return httpx.Response(401, json={"detail": "unauthorized"})
            if request.url.path == "/models":
                raise httpx.ConnectError("catalogue disconnect", request=request)
            return respond(request)

        transport.handler = handler
        accepted = _submit(stack.api, "readiness-auth-denial", 1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED"
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert paths == ["/health"]
        assert "/models/load" not in paths
        assert "/audio/generate" not in paths


async def test_per_request_timeout_is_min_of_read_timeout_and_remaining(
    tmp_path,
) -> None:
    """Each GET is bounded by ``min(request_timeout_seconds, remaining)``."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, request_timeout_seconds=2)
    try:
        loop = asyncio.get_running_loop()
        assert adapter._request_timeout(None) == 2.0
        for remainder in (0.25, 0.01, 0.0005):
            budget = adapter._request_timeout(loop.time() + remainder)
            assert 0 < budget <= max(remainder, 0.001)
            assert budget <= 2.0
        assert adapter._request_timeout(loop.time() + 30) == 2.0
        # An already expired window never falls back to the configured timeout:
        # the request gets the smallest positive budget, and the probe also
        # skips the catalogue GET entirely.
        assert adapter._request_timeout(loop.time() - 1) == 0.001
    finally:
        await adapter.aclose()


class TimeoutEnforcingListener:
    """Delay one path and emulate a transport enforcing the per-request budget.

    ``httpx.MockTransport`` does not enforce timeouts itself, so the handler
    reads the budget the adapter attached to the request and raises the same
    ``ReadTimeout`` a real transport would raise once the delay exceeds it.
    """

    def __init__(
        self,
        upstream: Upstream,
        *,
        delays: dict[str, float],
    ) -> None:
        self.upstream = upstream
        self.delays = delays
        self.budgets: dict[str, list[float]] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        delay = self.delays.get(path)
        if delay is None:
            return self.upstream(request)
        budget = (request.extensions.get("timeout") or {}).get("read")
        if isinstance(budget, (int, float)) and not isinstance(budget, bool):
            self.budgets.setdefault(path, []).append(float(budget))
            if delay > budget:
                await asyncio.sleep(max(float(budget), 0.0))
                raise httpx.ReadTimeout("read timed out", request=request)
        await asyncio.sleep(delay)
        return self.upstream(request)


async def test_health_consuming_the_window_skips_or_times_out_the_catalogue(
    tmp_path,
) -> None:
    """A slow ``/health`` cannot buy the catalogue a full request timeout."""

    upstream = Upstream()
    adapter = make_adapter(
        tmp_path, upstream, readiness_seconds=0.05, request_timeout_seconds=5
    )
    listener = TimeoutEnforcingListener(
        upstream, delays={"/health": 0.04, "/models": 2.0}
    )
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
    # The whole probe stays inside the 50 ms window (plus scheduling slack), not
    # the configured 5 s request timeout.
    assert elapsed < 0.5
    models_budgets = listener.budgets.get("/models", [])
    assert len(models_budgets) <= 1
    # If the catalogue GET was issued at all, its budget was the time left in
    # the window, never the configured timeout.
    assert all(0 < budget <= 0.05 for budget in models_budgets)
    assert _paths(upstream).count("/models") <= 1
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    snapshot = adapter.last_health
    assert snapshot is not None
    # Either the catalogue GET was skipped (expired) or it timed out (degraded).
    assert snapshot["expired"] is True or snapshot["status"] == "degraded"
    assert snapshot["qualified"] is False
