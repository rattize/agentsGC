"""Recheck 2bac20c — U03 (bounded HTTP exchange) and U04 (qualified bound).

U03: one monotonic readiness deadline must bound the *whole* HTTP exchange,
including reading the full response body, and no request may be issued after it
has elapsed.  The loopback tests below drive a real ``asyncio`` server that
sends headers immediately and trickles the body in small chunks every ~35 ms;
the refusal test proves a backoff that reaches the deadline never sends a
second GET.

U04: the ``service_max_duration`` observed while parsing ``/health`` is
probe-local.  A degraded probe must not replace the bound an earlier fully
verified probe qualified.  The value and the flag are published together only
on a fully ``ok`` probe or a successful load.

Everything runs on ``httpx.MockTransport`` or a loopback socket, with fixture
credentials, no CUDA, no model weights and no external service.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from studio.contracts.runtime import RuntimeFault
from tests.backends.conftest import run_plan
from tests.backends.test_stable_audio_http import (
    Upstream,
    make_adapter,
    stable_plan,
)
from tests.backends.test_stable_audio_readiness import DelayedListener
from tests.integration.recheck_support import AUDIO_MODEL, audio_stack
from tests.integration.support import OPERATOR

#: A minimal ``/health`` body, small enough that the loopback fixture streams it
#: in a handful of chunks while still being much slower than the window.
HEALTH_BODY = json.dumps(
    {
        "status": "ok",
        "cuda_available": True,
        "service_max_duration": 3,
    },
    separators=(",", ":"),
).encode("utf-8")

#: A minimal catalogue body.  The adapter is configured with short repo and
#: revision strings so the streamed body stays small.
MODELS_BODY = json.dumps(
    {
        "models": [
            {
                "name": "medium",
                "repo": "r/x",
                "revision": "r1",
                "cached": True,
            }
        ]
    },
    separators=(",", ":"),
).encode("utf-8")

SHORT_REPO = "r/x"
SHORT_REVISION = "r1"
#: 62-byte health body, 73-byte catalogue body: 8 and 10 chunks at 35 ms.
CHUNK = 8
CHUNK_DELAY = 0.035
WINDOW = 0.12


def _duration(adapter) -> dict[str, Any]:
    return dict(adapter.describe()[0]["input_schema"]["properties"]["duration"])


def _paths(upstream: Upstream) -> list[str]:
    return [request.url.path for request in upstream.requests]


def _duration_bounds(api) -> dict[str, Any]:
    response = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()["input_schema"]["properties"]["duration"]


def _audio_job(api, key: str, *, duration: float = 1):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "recheck4 fixture", "duration": duration},
        },
    )


# ---------------------------------------------------------------------------
# U03 — a real loopback server streams the body after the headers
# ---------------------------------------------------------------------------
@contextlib.asynccontextmanager
async def chunked_loopback(
    *,
    slow_path: str,
) -> AsyncIterator[tuple[int, list[str]]]:
    """Serve the health/catalogue fixtures, trickling only ``slow_path``.

    Headers are written immediately.  The slow path writes ``CHUNK`` bytes,
    waits ``CHUNK_DELAY`` and repeats, so the total body time (~0.3 s) is far
    longer than the readiness window while each individual read is shorter
    than the configured request timeout.  That is exactly the shape a per-read
    timeout cannot bound.
    """

    paths: list[str] = []
    tasks: set[asyncio.Task[Any]] = set()

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            tasks.add(task)
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split(b" ")[1].decode("ascii")
            paths.append(path)
            body = MODELS_BODY if path == "/models" else HEALTH_BODY
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            if path == slow_path:
                for offset in range(0, len(body), CHUNK):
                    await asyncio.sleep(CHUNK_DELAY)
                    writer.write(body[offset : offset + CHUNK])
                    await writer.drain()
            else:
                writer.write(body)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, asyncio.CancelledError):
                await writer.wait_closed()
            if task is not None:
                tasks.discard(task)

    server = await asyncio.start_server(handle, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, paths
    finally:
        server.close()
        await server.wait_closed()
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await task


async def _load_against_loopback(
    tmp_path: Path,
    *,
    slow_path: str,
) -> tuple[RuntimeFault, float, list[str], Any]:
    upstream = Upstream()
    adapter = make_adapter(
        tmp_path,
        upstream,
        readiness_seconds=WINDOW,
        model_repo=SHORT_REPO,
        model_revision=SHORT_REVISION,
    )
    assert adapter.client is not None
    await adapter.client.aclose()
    async with chunked_loopback(slow_path=slow_path) as (port, paths):
        adapter._client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False
        )
        plan = stable_plan(tmp_path, timeout_seconds=5)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            with pytest.raises(RuntimeFault) as caught:
                await adapter.load(plan)
        finally:
            elapsed = loop.time() - started
            await adapter.aclose()
    return caught.value, elapsed, paths, adapter


async def test_a_slow_health_body_is_bounded_by_the_window(tmp_path) -> None:
    """The 120 ms window, not the per-read timeout, ends a trickled /health."""

    fault, elapsed, paths, adapter = await _load_against_loopback(
        tmp_path, slow_path="/health"
    )

    assert fault.code == "MODEL_UNAVAILABLE"
    # On the audited base the full body took ~0.29 s; the fix ends the exchange
    # at the window.
    assert 0.10 <= elapsed < 0.25, elapsed
    assert paths == ["/health"]
    assert "/models" not in paths
    assert "/models/load" not in paths
    assert "/audio/generate" not in paths
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["expired"] is True
    assert snapshot["status"] == "degraded"
    assert snapshot["max_duration"] is None
    assert snapshot["qualified"] is False


async def test_a_slow_models_body_is_bounded_by_the_window(tmp_path) -> None:
    """The same window bounds the catalogue exchange, body included."""

    fault, elapsed, paths, adapter = await _load_against_loopback(
        tmp_path, slow_path="/models"
    )

    assert fault.code == "MODEL_UNAVAILABLE"
    assert 0.10 <= elapsed < 0.25, elapsed
    # The catalogue GET was issued once and cancelled at the window; no retry,
    # no load and no generation followed.
    assert paths == ["/health", "/models"]
    assert "/models/load" not in paths
    assert "/audio/generate" not in paths
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["expired"] is True
    assert snapshot["status"] == "degraded"
    # /health completed, so its raw value is visible but unqualified.
    assert snapshot["max_duration"] == 3.0
    assert snapshot["qualified"] is False


async def test_a_refusal_retry_never_sends_after_the_window(tmp_path) -> None:
    """A 35 ms window with persistent refusals sends exactly one /health."""

    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=0.035)
    loop = asyncio.get_running_loop()
    started = loop.time()
    attempts: list[tuple[str, float]] = []

    def refused(request: httpx.Request) -> httpx.Response:
        attempts.append((request.url.path, loop.time() - started))
        raise httpx.ConnectError("fixture listener is still starting", request=request)

    client = adapter.client
    assert client is not None
    transport = client._transport
    assert isinstance(transport, httpx.MockTransport)
    transport.handler = refused
    plan = stable_plan(tmp_path, timeout_seconds=5)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        elapsed = loop.time() - started
        await adapter.aclose()

    assert caught.value.code == "MODEL_UNAVAILABLE"
    # On the audited base the sleep reached the deadline and a second /health
    # was sent at ~35.6 ms.
    assert len(attempts) == 1, attempts
    assert attempts[0][0] == "/health"
    assert attempts[0][1] < 0.035
    assert 0.03 <= elapsed < 0.2, elapsed
    assert _paths(upstream) == []
    assert "/models/load" not in _paths(upstream)
    assert upstream.generate_requests == []
    snapshot = adapter.last_health
    assert snapshot is not None
    assert snapshot["status"] == "offline"
    assert snapshot["expired"] is True


async def test_a_probe_inside_a_short_window_still_loads_and_generates_once(
    tmp_path,
) -> None:
    """A probe that finishes inside the 120 ms window keeps the one-POST rule."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, readiness_seconds=WINDOW)
    listener = DelayedListener(upstream, path="/health", delay=0.06)
    client = adapter.client
    assert client is not None
    transport = client._transport
    assert isinstance(transport, httpx.MockTransport)
    transport.handler = listener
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
    assert [item.format for item in result.artifacts] == ["wav"]
    assert _duration(adapter)["maximum"] == 3.0


# ---------------------------------------------------------------------------
# U04 — a failed/degraded probe cannot replace a qualified bound
# ---------------------------------------------------------------------------
async def test_a_failed_catalogue_probe_cannot_replace_the_qualified_bound(
    tmp_path,
) -> None:
    """Qualify 3 s, then observe 20 s with a 503 catalogue: still 3/3."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    try:
        assert await adapter.health() == "ok"
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0
        assert _duration(adapter)["default"] == 3.0

        upstream.health_max_duration = 20
        upstream.models_status = 503
        assert await adapter.health() == "degraded"

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    # The previous qualified value and flag are untouched.
    assert qualified is True
    assert published["maximum"] == 3.0
    assert published["default"] == 3.0
    # The raw probe value is still visible, marked as not published.
    assert snapshot is not None
    assert snapshot["status"] == "degraded"
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is False


async def test_a_fully_ok_reprobe_publishes_the_new_bound(tmp_path) -> None:
    """After the degraded probe, a fully ok probe publishes 20 together."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    try:
        assert await adapter.health() == "ok"
        upstream.health_max_duration = 20
        upstream.models_status = 503
        assert await adapter.health() == "degraded"
        assert _duration(adapter)["maximum"] == 3.0

        upstream.models_status = 200
        assert await adapter.health() == "ok"

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert qualified is True
    assert published["maximum"] == 20.0
    assert published["default"] == 10.0
    assert snapshot is not None
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is True


async def test_a_failed_load_clears_and_keeps_the_bound_unqualified(tmp_path) -> None:
    """Qualified 3 s, then a load that observes 30 s fails: advertise 30."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    try:
        assert await adapter.health() == "ok"
        assert _duration(adapter)["maximum"] == 3.0

        upstream.health_max_duration = 30
        upstream.load_status = 500
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_ERROR"
    assert qualified is False
    assert published["maximum"] == 30.0
    assert snapshot is not None
    assert snapshot["max_duration"] == 30.0
    assert snapshot["qualified"] is False


async def test_a_degraded_diagnostic_before_the_first_load_publishes_nothing(
    tmp_path,
) -> None:
    """A diagnostic-first 20 s observation stays probe-local, then load wins."""

    upstream = Upstream()
    upstream.health_max_duration = 20
    upstream.models_status = 503
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    try:
        assert await adapter.health() == "degraded"
        before = _duration(adapter)
        before_qualified = adapter.qualified
        before_snapshot = adapter.last_health

        upstream.health_max_duration = 3
        upstream.models_status = 200
        await adapter.load(plan)
        after = _duration(adapter)
        after_qualified = adapter.qualified
        after_snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert before_qualified is False
    assert before["maximum"] == 30.0
    assert before_snapshot is not None
    assert before_snapshot["max_duration"] == 20.0
    assert before_snapshot["qualified"] is False
    assert after_qualified is True
    assert after["maximum"] == 3.0
    assert after_snapshot is not None
    assert after_snapshot["qualified"] is True


async def test_a_degraded_probe_finishing_after_a_load_cannot_overwrite_it(
    tmp_path,
) -> None:
    """A diagnostic observing 20 s after a load qualified 3 s is ignored."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    kind: contextvars.ContextVar[str] = contextvars.ContextVar(
        "recheck4_probe_kind", default="load"
    )
    client = adapter.client
    assert client is not None
    transport = client._transport
    assert isinstance(transport, httpx.MockTransport)
    respond = transport.handler

    async def handler(request: httpx.Request) -> httpx.Response:
        if kind.get() == "diagnostic":
            if request.url.path == "/health":
                # Capture the 20 s observation, then let the load finish first.
                await asyncio.sleep(0.05)
                return httpx.Response(
                    200,
                    json={
                        "status": "ok",
                        "cuda_available": True,
                        "service_max_duration": 20,
                    },
                )
            if request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
        return respond(request)

    transport.handler = handler

    async def diagnostic() -> str:
        kind.set("diagnostic")
        return await adapter.health()

    task = asyncio.create_task(diagnostic())
    try:
        await asyncio.sleep(0)
        await adapter.load(plan)
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0
        assert await task == "degraded"

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await adapter.aclose()

    assert qualified is True
    assert published["maximum"] == 3.0
    assert published["default"] == 3.0
    assert snapshot is not None
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is False


# ---------------------------------------------------------------------------
# U04 — the same sequence through REST (real Core registry refresh)
# ---------------------------------------------------------------------------
def test_a_failed_catalogue_diagnostic_keeps_the_rest_bound(tmp_path: Path) -> None:
    """The audit sequence: REST/describe keep 3/3 after health reports 20 s."""

    with audio_stack(tmp_path) as stack:
        failing = {"catalogue": False}

        def reply(request: httpx.Request) -> httpx.Response:
            if failing["catalogue"] and request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
            return stack.upstream(request)

        transport = stack.adapter.client._transport
        transport.handler = reply

        # A diagnostic refresh qualifies the observed 3 s.
        assert stack.api.get("/v1/backends", headers=OPERATOR).status_code == 200
        before = _duration_bounds(stack.api)
        assert (before["maximum"], before["default"]) == (3.0, 3.0)
        assert _audio_job(stack.api, "recheck4-before-probe", duration=4).status_code == 422

        # health now reports 20 s, but the catalogue is broken.
        stack.upstream.max_duration = 20
        failing["catalogue"] = True
        assert stack.api.get("/v1/backends", headers=OPERATOR).status_code == 200

        after = _duration_bounds(stack.api)
        rejected = _audio_job(stack.api, "recheck4-after-probe", duration=4)
        adapter_duration = stack.adapter.describe()[0]["input_schema"]["properties"][
            "duration"
        ]
        qualified = stack.adapter.qualified
        snapshot = stack.adapter.last_health

        # A fully ok re-probe publishes the new bound.
        failing["catalogue"] = False
        assert stack.api.get("/v1/backends", headers=OPERATOR).status_code == 200
        published = _duration_bounds(stack.api)
        published_qualified = stack.adapter.qualified
        published_snapshot = stack.adapter.last_health

    # On the audited base these became 20/10.
    assert (after["maximum"], after["default"]) == (3.0, 3.0)
    assert (adapter_duration["maximum"], adapter_duration["default"]) == (3.0, 3.0)
    assert qualified is True
    assert snapshot is not None
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is False
    # The degraded probe also makes the backend unhealthy, so Core refuses the
    # submit before parameter validation (the audit observed the same
    # 422 -> 503).  What matters for U04 is that it is never accepted under the
    # widened bound the base advertised, and that the advertised maximum above
    # is still 3 s: with the bound intact the request could not pass validation
    # even if the backend were healthy.
    assert rejected.status_code == 503, rejected.text
    assert rejected.json()["code"] == "MODEL_UNAVAILABLE"

    assert published_qualified is True
    assert (published["maximum"], published["default"]) == (20.0, 10.0)
    assert published_snapshot is not None
    assert published_snapshot["qualified"] is True
