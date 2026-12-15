"""T04: only a qualified snapshot advertises the observed duration bound.

The re-audit found that the adapter recorded ``service_max_duration`` at probe
time: after a load observed 3 s and the first generation failed, ``describe()``
still advertised the configured 30 s (and a failed load would have advertised
an unconfirmed 3 s).  These regressions drive the real adapter through
``httpx.MockTransport`` only: no sockets, CUDA, unit or model weights.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from studio.contracts.runtime import RuntimeFault
from tests.backends.conftest import run_plan
from tests.backends.test_stable_audio_http import (
    Upstream,
    make_adapter,
    stable_plan,
)


def _duration(adapter) -> dict:
    return dict(adapter.describe()[0]["input_schema"]["properties"]["duration"])


def _paths(upstream: Upstream) -> list[str]:
    return [request.url.path for request in upstream.requests]


async def test_a_failed_load_keeps_the_configured_maximum(tmp_path) -> None:
    """A probed 3 s limit is not advertised when ``POST /models/load`` fails."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    upstream.load_status = 500
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
        duration = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
        requests_after_describe = len(upstream.requests)
        _duration(adapter)
    finally:
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_ERROR"
    # The observed value is recorded and visible, but not advertised.
    assert snapshot is not None
    assert snapshot["max_duration"] == 3.0
    assert snapshot["qualified"] is False
    assert qualified is False
    assert duration["maximum"] == 30.0
    assert duration["default"] <= duration["maximum"]
    assert _paths(upstream).count("/models/load") == 1
    assert _paths(upstream).count("/health") == 1
    assert _paths(upstream).count("/models") == 1
    # ``describe`` never performs I/O.
    assert len(upstream.requests) == requests_after_describe


async def test_a_successful_retry_publishes_the_qualified_maximum(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 3
    upstream.load_status = 500
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    try:
        with pytest.raises(RuntimeFault):
            await adapter.load(plan)
        before = _duration(adapter)

        upstream.load_status = 200
        await adapter.load(plan)
        after = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert before["maximum"] == 30.0
    assert after["maximum"] == 3.0
    assert after["default"] == 3.0
    assert after["minimum"] <= after["default"] <= after["maximum"]
    assert qualified is True
    assert snapshot is not None
    assert snapshot["qualified"] is True
    assert snapshot["max_duration"] == 3.0
    assert _paths(upstream).count("/models/load") == 2


async def test_a_load_attempt_starts_unqualified(tmp_path) -> None:
    """The flag is cleared before the probe, so a failing retry cannot inherit it."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    client = adapter.client
    assert client is not None
    transport = client._transport
    respond = transport.handler
    seen: list[bool] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models/load":
            seen.append(adapter.qualified)
        return respond(request)

    transport.handler = handler
    try:
        await adapter.load(plan)
        assert seen == [False]
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0

        upstream.load_status = 500
        with pytest.raises(RuntimeFault):
            await adapter.load(plan)
        failed = _duration(adapter)
        qualified = adapter.qualified
    finally:
        await adapter.aclose()

    # The second attempt was unqualified before its POST and stayed unqualified.
    assert seen == [False, False]
    assert failed["maximum"] == 30.0
    assert qualified is False


async def test_a_failed_generation_does_not_revoke_the_qualified_maximum(
    tmp_path,
) -> None:
    """Load ok + generate 500 still advertises 3 s; no extra load POST."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    upstream.generate_status = 500
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1, "ogg": False})
    try:
        await adapter.load(plan)
        assert _duration(adapter)["maximum"] == 3.0
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
        after_failure = _duration(adapter)
        qualified_after_failure = adapter.qualified
        loads_after_failure = _paths(upstream).count("/models/load")

        # The next generation of the same worker still uses the bound and does
        # not repeat the load.
        upstream.generate_status = 202
        result, _ = await run_plan(adapter, plan)
        after_success = _duration(adapter)
        loads_after_success = _paths(upstream).count("/models/load")
    finally:
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_ERROR"
    assert after_failure["maximum"] == 3.0
    assert after_failure["default"] == 3.0
    assert qualified_after_failure is True
    assert loads_after_failure == 1
    assert len(upstream.generate_requests) == 2
    assert [item.format for item in result.artifacts] == ["wav"]
    assert after_success["maximum"] == 3.0
    assert loads_after_success == 1


def test_describe_and_last_health_never_probe(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert adapter.qualified is False
        assert adapter.last_health is None
        assert _duration(adapter)["maximum"] == 30.0
        assert upstream.requests == []
    finally:
        asyncio.run(adapter.aclose())
