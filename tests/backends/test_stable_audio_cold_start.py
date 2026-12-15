"""R01: the adapter's local cold-start proof and advertised schema bounds."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from studio.backends.stable_audio import StableAudioAdapter
from tests.backends.test_stable_audio_http import Upstream, make_adapter

UNIT = "creation-audio-fixture.service"


def _adapter(tmp_path: Path, upstream: Upstream, **overrides: object) -> StableAudioAdapter:
    overrides.setdefault("unit", UNIT)
    return make_adapter(tmp_path, upstream, **overrides)


def test_cold_start_ready_is_local_evidence_only(tmp_path) -> None:
    upstream = Upstream()
    adapter = _adapter(tmp_path, upstream)
    try:
        assert adapter.cold_start_ready() is True
        # The proof must not contact the service.
        assert upstream.requests == []
    finally:
        asyncio.run(adapter.aclose())


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"enabled": False}, id="disabled"),
        pytest.param({"unit": None}, id="no-dedicated-unit"),
        pytest.param({"model_revision": None}, id="unpinned-revision"),
        pytest.param({"base_url": None}, id="no-endpoint"),
        pytest.param({"token_file": "/nonexistent/stable-audio.token"}, id="no-credentials"),
    ],
)
def test_cold_start_ready_requires_every_local_prerequisite(tmp_path, overrides) -> None:
    upstream = Upstream()
    adapter = _adapter(tmp_path, upstream, **overrides)
    try:
        assert adapter.cold_start_ready() is False
        assert upstream.requests == []
    finally:
        asyncio.run(adapter.aclose())


def test_describe_clamps_default_to_the_observed_maximum(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = _adapter(tmp_path, upstream)
    try:
        assert asyncio.run(adapter.health()) == "ok"
        duration = adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert duration["maximum"] == 3.0
        assert duration["minimum"] <= duration["default"] <= duration["maximum"]
    finally:
        asyncio.run(adapter.aclose())


def test_describe_clamps_default_to_the_configured_limit(tmp_path) -> None:
    upstream = Upstream()
    adapter = _adapter(tmp_path, upstream, service_max_duration=2)
    try:
        duration = adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert duration["maximum"] == 2.0
        assert duration["default"] <= 2.0
        # No probe happened just by describing the model.
        assert upstream.requests == []
    finally:
        asyncio.run(adapter.aclose())
