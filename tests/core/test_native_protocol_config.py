"""A16-D02: unknown Stable Audio protocols fail configuration loading.

The real application factory must raise ``ConfigError`` before ``Container``
creation, ``Runtime.start()``, HTTP client creation/communication or any
managed-unit action.  Everything here is local instrumentation only: no
sockets, CUDA, systemd or model weights are used.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from studio import app as studio_app
from studio.core.config import ConfigError, load_settings
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.core.test_managed_cold_start import _audio_config
from tests.integration.support import base_config, write_config

MODEL = "stable-audio"


def _config_with_protocol(tmp_path: Path, protocol: object) -> Path:
    config = _audio_config(tmp_path)
    config["profiles"]["mock"]["backends"][MODEL]["protocol"] = protocol
    return write_config(tmp_path / "studio.yaml", config)


@pytest.mark.parametrize(
    "protocol",
    [
        pytest.param("", id="empty"),
        pytest.param("NATIVE", id="wrong-case-native"),
        pytest.param("Extended", id="wrong-case-extended"),
        pytest.param(" native", id="leading-whitespace"),
        pytest.param("native ", id="trailing-whitespace"),
        pytest.param("auto", id="unknown"),
        pytest.param("Native", id="mixed-case"),
        pytest.param(None, id="null"),
        pytest.param(1, id="integer"),
        pytest.param(True, id="boolean"),
        pytest.param(["native"], id="list"),
        pytest.param({"name": "native"}, id="mapping"),
    ],
)
def test_unknown_stable_audio_protocol_is_a_config_error(
    tmp_path: Path, protocol: object
) -> None:
    path = _config_with_protocol(tmp_path, protocol)
    with pytest.raises(ConfigError, match="protocol"):
        load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")


@pytest.mark.parametrize("backend", ["http-driver", "stable-audio-type"])
@pytest.mark.parametrize("protocol", ["", "unknown", "NATIVE", " native", None, 1])
def test_each_stable_audio_backend_shape_is_validated(
    tmp_path: Path, backend: str, protocol: object
) -> None:
    config = base_config()
    body: dict[str, Any] = {
        "type": "http" if backend == "http-driver" else "stable-audio",
        "enabled": False,
        "protocol": protocol,
    }
    if backend == "http-driver":
        body["driver"] = "stable-audio"
    config["profiles"]["mock"]["backends"]["audio"] = body
    path = write_config(tmp_path / "studio.yaml", config)
    with pytest.raises(ConfigError, match="protocol"):
        load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")


@pytest.mark.parametrize("protocol", ["native", "extended"])
def test_explicit_valid_protocols_load(tmp_path: Path, protocol: str) -> None:
    path = _config_with_protocol(tmp_path, protocol)
    settings = load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")
    assert settings.backends[MODEL]["protocol"] == protocol


def test_absent_protocol_defaults_to_extended(tmp_path: Path) -> None:
    config = _audio_config(tmp_path)
    assert "protocol" not in config["profiles"]["mock"]["backends"][MODEL]
    path = write_config(tmp_path / "studio.yaml", config)
    settings = load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")
    assert "protocol" not in settings.backends[MODEL]


def test_non_stable_audio_http_backend_ignores_protocol(tmp_path: Path) -> None:
    config = base_config()
    config["profiles"]["mock"]["backends"]["other"] = {
        "type": "http",
        "enabled": False,
        "protocol": "arbitrary-driver-value",
    }
    path = write_config(tmp_path / "studio.yaml", config)
    settings = load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")
    assert settings.backends["other"]["protocol"] == "arbitrary-driver-value"


def test_invalid_protocol_is_rejected_for_a_disabled_backend(tmp_path: Path) -> None:
    path = _config_with_protocol(tmp_path, "bogus")
    # Disabled backends are still configured values and must be rejected.
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["profiles"]["mock"]["backends"][MODEL]["enabled"] = False
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config_path=path, profile="mock", data_dir=tmp_path / "data")


def test_shipped_examples_select_native_explicitly() -> None:
    root = Path(__file__).resolve().parents[2]
    managed = yaml.safe_load(
        (root / "config" / "managed.example.yaml").read_text(encoding="utf-8")
    )
    ops = yaml.safe_load(
        (root / "ops" / "stable-audio" / "studio.backend.example.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert managed["backends"]["stable-audio"]["protocol"] == "native"
    assert ops["backends"]["stable-audio"]["protocol"] == "native"
    for block in (
        managed["backends"]["stable-audio"],
        ops["backends"]["stable-audio"],
    ):
        assert block["model"] == "medium"
        assert block["model_repo"] == "stabilityai/stable-audio-3-medium"
        assert block["model_revision"] == "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
        assert (
            block["implementation_revision"]
            == "4007b6f2987bcb760626c2b4ae3e3541753984e9"
        )


def test_real_app_startup_rejects_unknown_protocol_with_zero_side_effects(
    tmp_path: Path, monkeypatch
) -> None:
    path = _config_with_protocol(tmp_path, "bogus")
    counts = {
        "container": 0,
        "adapter_build": 0,
        "http_client": 0,
        "http_send": 0,
        "runtime_start": 0,
        "runtime_close": 0,
        "unit_start": 0,
        "unit_stop": 0,
    }

    def forbidden_container(*args: object, **kwargs: object) -> None:
        counts["container"] += 1
        raise AssertionError("Container must not be created")

    def forbidden_client(*args: object, **kwargs: object) -> None:
        counts["http_client"] += 1
        raise AssertionError("an HTTP client must not be created")

    def forbidden_build(*args: object, **kwargs: object) -> None:
        counts["adapter_build"] += 1
        raise AssertionError("adapters must not be built")

    async def forbidden_send(*args: object, **kwargs: object) -> None:
        counts["http_send"] += 1
        raise AssertionError("no outbound HTTP request may be sent")

    async def spy_runtime_start(self: object) -> None:
        counts["runtime_start"] += 1

    async def spy_runtime_close(self: object) -> None:
        counts["runtime_close"] += 1

    def spy_unit_start(self: object) -> None:
        counts["unit_start"] += 1

    def spy_unit_stop(self: object) -> None:
        counts["unit_stop"] += 1

    original_client = httpx.AsyncClient
    monkeypatch.setattr(studio_app, "Container", forbidden_container)
    monkeypatch.setattr(
        "studio.backends.build_adapters", forbidden_build
    )
    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    monkeypatch.setattr(original_client, "send", forbidden_send)
    monkeypatch.setattr(RuntimeService, "start", spy_runtime_start)
    monkeypatch.setattr(RuntimeService, "close", spy_runtime_close)
    monkeypatch.setattr(FakeUnitController, "start", spy_unit_start)
    monkeypatch.setattr(FakeUnitController, "stop", spy_unit_stop)

    with pytest.raises(ConfigError, match="protocol"):
        studio_app.create_app(
            data_dir=tmp_path / "data",
            config_path=path,
            profile="mock",
        )

    assert counts == {
        "container": 0,
        "adapter_build": 0,
        "http_client": 0,
        "http_send": 0,
        "runtime_start": 0,
        "runtime_close": 0,
        "unit_start": 0,
        "unit_stop": 0,
    }
