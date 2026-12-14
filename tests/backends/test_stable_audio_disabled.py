"""Feature-off configuration: no network client and no ready model."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml

from studio.backends import build_adapters
from studio.contracts.runtime import Progress, RuntimeFault
from studio.core import schema
from tests.backends.conftest import make_plan

REPO_ROOT = Path(__file__).resolve().parents[2]


def _settings(tmp_path, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "type": "http",
        "driver": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:8321",
        "token_file": str(tmp_path / "does-not-exist.token"),
        "installation": "missing",
        "availability": "unqualified",
    }
    body.update(overrides)
    return {"stable-audio": body}


def test_disabled_factory_does_not_construct_a_network_client(
    tmp_path, monkeypatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("a network client must not be constructed")

    monkeypatch.setattr(httpx, "AsyncClient", explode)
    adapters = build_adapters(_settings(tmp_path))
    assert set(adapters) == {"stable-audio"}
    assert adapters["stable-audio"].client is None


def test_disabled_model_is_not_advertised_as_ready(tmp_path) -> None:
    adapter = build_adapters(_settings(tmp_path))["stable-audio"]
    document = dict(adapter.describe()[0])
    schema.validate("Model", document)
    assert document["availability"] == "disabled"
    assert document["mock"] is False
    assert document["resources"]["lane"] == "gpu"
    assert document["resources"]["peak_vram_mib"] is None
    assert document["output_formats"] == ["wav", "ogg"]


async def test_disabled_health_is_offline(tmp_path) -> None:
    adapter = build_adapters(_settings(tmp_path))["stable-audio"]
    assert await adapter.health() == "offline"


async def test_disabled_adapter_rejects_load_and_run(tmp_path) -> None:
    adapter = build_adapters(_settings(tmp_path))["stable-audio"]
    plan = make_plan(
        tmp_path,
        model_id="stable-audio",
        backend_id="stable-audio",
        lane="gpu",
        parameters={"prompt": "anything", "duration": 5},
    )

    with pytest.raises(RuntimeFault) as load_error:
        await adapter.load(plan)
    assert load_error.value.code == "MODEL_UNAVAILABLE"

    async def emit(_: Progress) -> None:
        return None

    with pytest.raises(RuntimeFault) as run_error:
        await adapter.run(plan, emit)
    assert run_error.value.code == "MODEL_UNAVAILABLE"


async def test_enabled_without_base_url_is_not_contacted(tmp_path) -> None:
    adapter = build_adapters(
        _settings(
            tmp_path,
            enabled=True,
            base_url=None,
            availability="ready",
            installation="installed",
            peak_vram_mib=5120,
        )
    )["stable-audio"]
    assert adapter.client is None
    document = dict(adapter.describe()[0])
    schema.validate("Model", document)
    assert document["availability"] == "unhealthy"
    assert await adapter.health() == "offline"

    plan = make_plan(
        tmp_path,
        model_id="stable-audio",
        backend_id="stable-audio",
        lane="gpu",
        parameters={"prompt": "anything", "duration": 5},
    )
    with pytest.raises(RuntimeFault) as caught:
        await adapter.load(plan)
    assert caught.value.code == "MODEL_UNAVAILABLE"


async def test_enabled_with_an_invalid_base_url_is_not_contacted(tmp_path) -> None:
    adapter = build_adapters(
        _settings(
            tmp_path,
            enabled=True,
            base_url="http://host:not-a-port",
            availability="unqualified",
            installation="installed",
        )
    )["stable-audio"]
    assert adapter.client is None
    document = dict(adapter.describe()[0])
    schema.validate("Model", document)
    assert document["availability"] == "unhealthy"
    assert await adapter.health() == "offline"


async def test_enabled_without_measured_peak_is_unqualified(tmp_path) -> None:
    adapter = build_adapters(
        _settings(
            tmp_path,
            enabled=True,
            availability="ready",
            installation="installed",
        )
    )["stable-audio"]
    try:
        document = dict(adapter.describe()[0])
        schema.validate("Model", document)
        assert document["availability"] == "unqualified"
        assert document["resources"]["peak_vram_mib"] is None
    finally:
        await adapter.aclose()


async def test_enabled_with_measured_peak_is_ready(tmp_path) -> None:
    adapter = build_adapters(
        _settings(
            tmp_path,
            enabled=True,
            availability="ready",
            installation="installed",
            peak_vram_mib=5120,
        )
    )["stable-audio"]
    try:
        document = dict(adapter.describe()[0])
        schema.validate("Model", document)
        assert document["availability"] == "ready"
        assert document["resources"]["peak_vram_mib"] == 5120
    finally:
        await adapter.aclose()


def test_other_http_backends_are_not_mistaken_for_stable_audio(tmp_path) -> None:
    settings = {"other": {"type": "http", "enabled": True, "base_url": "http://127.0.0.1:9000"}}
    assert build_adapters(settings) == {}


def test_ops_example_is_disabled_and_constructs_no_client() -> None:
    document = yaml.safe_load(
        (REPO_ROOT / "ops" / "stable-audio" / "studio.backend.example.yaml").read_text(
            encoding="utf-8"
        )
    )
    block = document["backends"]["stable-audio"]
    assert block["enabled"] is False
    assert {"base_url", "token_file", "unit", "service_max_duration"} <= set(block)

    adapter = build_adapters({"stable-audio": block})["stable-audio"]
    assert adapter.client is None
    assert adapter.describe()[0]["availability"] == "disabled"


async def test_enabled_factory_defers_the_token_file_read(tmp_path, monkeypatch) -> None:
    def explode(*args: object, **kwargs: object) -> str:
        raise AssertionError("the token file must be read lazily")

    monkeypatch.setattr(Path, "read_text", explode)
    adapter = build_adapters(
        _settings(
            tmp_path,
            enabled=True,
            availability="unqualified",
            installation="installed",
        )
    )["stable-audio"]
    try:
        assert adapter.client is not None
    finally:
        await adapter.aclose()
