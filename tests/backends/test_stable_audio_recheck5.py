"""Recheck 210ad7f — V06: a successful load qualifies only its own probe.

The re-audit held ``POST /models/load``, let a diagnostic ``health()`` observe a
degraded 20 s service (catalogue 503) and then released the load.  The load's
own probe had observed 3 s, and ``describe()``/``qualified`` kept publishing
that 3 s bound, but the success path stamped ``qualified=True`` onto whatever
``_last_health`` happened to be at the time — the diagnostic's 20 s snapshot.

These regressions drive the real ``StableAudioAdapter`` over
``httpx.MockTransport`` only: no sockets, CUDA, unit, weights or network.
"""

from __future__ import annotations

import asyncio
import contextlib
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
from tests.integration.recheck_support import AUDIO_MODEL, audio_stack
from tests.integration.support import OPERATOR


def _duration(adapter) -> dict[str, Any]:
    return dict(adapter.describe()[0]["input_schema"]["properties"]["duration"])


def _paths(upstream: Upstream) -> list[str]:
    return [request.url.path for request in upstream.requests]


class _HeldLoad:
    """Hold exactly one ``POST /models/load`` until the test releases it.

    The readiness probe (``/health`` + ``/models``) of the load runs to
    completion first, so a diagnostic started while the POST is parked is the
    audit's ordering: the diagnostic finishes, then the load does.
    """

    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.loading = asyncio.Event()
        self.proceed = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/models/load":
            self.loading.set()
            await self.proceed.wait()
        return self.upstream(request)

    def arm(self, adapter) -> None:
        transport = adapter.client._transport
        assert isinstance(transport, httpx.MockTransport)
        transport.handler = self

    async def wait_for_load(self) -> None:
        await asyncio.wait_for(self.loading.wait(), 3)

    def release(self) -> None:
        self.proceed.set()


async def _degrade_the_diagnostic(upstream: Upstream) -> str:
    """Observe a 20 s bound with a broken catalogue while the load is held."""

    upstream.health_max_duration = 20
    upstream.models_status = 503
    return "degraded"


async def test_a_concurrent_degraded_diagnostic_is_not_qualified_by_the_load(
    tmp_path,
) -> None:
    """The audit sequence: load 3 s, diagnostic 20 s degraded, load succeeds."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    held = _HeldLoad(upstream)
    held.arm(adapter)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    task = asyncio.create_task(adapter.load(plan))
    try:
        await held.wait_for_load()
        assert await _degrade_the_diagnostic(upstream) == "degraded"
        assert await adapter.health() == "degraded"
        before = adapter.last_health
        assert before is not None
        assert (before["max_duration"], before["qualified"]) == (20.0, False)

        held.release()
        await asyncio.wait_for(task, 3)

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        held.release()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(task, return_exceptions=True)
        await adapter.aclose()

    # The load publishes the 3 s bound its own probe observed...
    assert qualified is True
    assert published["maximum"] == 3.0
    assert published["default"] == 3.0
    # ...and does not mark the diagnostic's 20 s observation as qualified.
    assert snapshot is not None
    assert snapshot["status"] == "degraded"
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is False
    assert _paths(upstream).count("/models/load") == 1


async def test_a_load_without_a_concurrent_probe_qualifies_its_own_snapshot(
    tmp_path,
) -> None:
    """The un-contended load still marks the snapshot it captured as qualified."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    try:
        await adapter.load(plan)

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert qualified is True
    assert published["maximum"] == 3.0
    assert snapshot is not None
    assert snapshot["status"] == "ok"
    assert snapshot["max_duration"] == 3.0
    assert snapshot["qualified"] is True
    assert _paths(upstream).count("/models/load") == 1


async def test_a_failed_load_never_qualifies_a_concurrent_diagnostic(tmp_path) -> None:
    """A failed load publishes nothing and leaves the 20 s diagnostic unqualified."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    upstream.load_status = 500
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    held = _HeldLoad(upstream)
    held.arm(adapter)
    plan = stable_plan(tmp_path, parameters={"duration": 1})
    task = asyncio.create_task(adapter.load(plan))
    try:
        await held.wait_for_load()
        assert await _degrade_the_diagnostic(upstream) == "degraded"
        assert await adapter.health() == "degraded"

        held.release()
        with pytest.raises(RuntimeFault) as caught:
            await asyncio.wait_for(task, 3)

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        held.release()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(task, return_exceptions=True)
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_ERROR"
    # The configured/service bound stays advertised, unqualified.
    assert qualified is False
    assert published["maximum"] == 30.0
    assert snapshot is not None
    assert snapshot["max_duration"] == 20.0
    assert snapshot["qualified"] is False
    assert _paths(upstream).count("/models/load") == 1


async def test_a_failed_generation_keeps_the_qualified_snapshot(tmp_path) -> None:
    """Load ok + generate 500 keeps the load's 3 s snapshot and flag."""

    upstream = Upstream()
    upstream.health_max_duration = 3
    upstream.generate_status = 500
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 1, "ogg": False})
    try:
        await adapter.load(plan)
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)

        published = _duration(adapter)
        qualified = adapter.qualified
        snapshot = adapter.last_health
    finally:
        await adapter.aclose()

    assert caught.value.code == "UPSTREAM_ERROR"
    assert qualified is True
    assert published["maximum"] == 3.0
    assert published["default"] == 3.0
    assert snapshot is not None
    assert snapshot["max_duration"] == 3.0
    assert snapshot["qualified"] is True
    assert _paths(upstream).count("/models/load") == 1


def test_rest_keeps_the_three_second_bound_after_the_held_load(tmp_path: Path) -> None:
    """The same sequence through REST: the registry refresh publishes 3/3."""

    with audio_stack(tmp_path) as stack:
        adapter = stack.adapter
        upstream = stack.upstream
        held = _HeldLoad(upstream)
        catalogue = {"broken": False}

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/models/load":
                held.loading.set()
                await held.proceed.wait()
            if catalogue["broken"] and request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
            # The fixture upstream answers directly: the load is held here, not
            # by the fake unit lifecycle, so the transport's stopped-unit guard
            # is intentionally not in the path.
            return upstream(request)

        adapter.client._transport.handler = handler

        async def scenario() -> None:
            plan = stable_plan(tmp_path, parameters={"duration": 1})
            task = asyncio.create_task(adapter.load(plan))
            try:
                await held.wait_for_load()
                catalogue["broken"] = True
                upstream.max_duration = 20
                assert await adapter.health() == "degraded"
                held.release()
                await asyncio.wait_for(task, 3)
            finally:
                held.release()
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())

        # The dispatcher's post-load refresh publishes describe() to REST.
        stack.container.refresh_catalog()
        response = stack.api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
        assert response.status_code == 200, response.text
        duration = response.json()["input_schema"]["properties"]["duration"]
        qualified = adapter.qualified
        snapshot = adapter.last_health

    assert (duration["maximum"], duration["default"]) == (3.0, 3.0)
    assert qualified is True
    assert snapshot is not None
    assert (snapshot["max_duration"], snapshot["qualified"]) == (20.0, False)

