"""Startup wiring: backend health, ownership bindings and idle confirmation."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from studio.backends import build_adapters
from studio.core.config import ConfigError, load_settings
from studio.runtime import build_runtime
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}
REPO_ROOT = Path(__file__).resolve().parents[2]


class HealthAdapter(FakeAdapter):
    def __init__(self, status: str = "ok") -> None:
        super().__init__()
        self.status = status

    async def health(self) -> str:
        return self.status


def _model(container) -> dict:
    return container.registry.get(MODEL["id"], MODEL["version"]).document


def test_unhealthy_backend_downgrades_and_recovers(tmp_path) -> None:
    adapter = HealthAdapter("degraded")
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=adapter, clock=FakeClock()
    )
    try:
        assert _model(container)["availability"] == "ready"
        asyncio.run(container.refresh_availability())
        assert _model(container)["availability"] == "unhealthy"
        adapter.status = "ok"
        asyncio.run(container.refresh_availability())
        assert _model(container)["availability"] == "ready"
    finally:
        container.close()


def test_health_does_not_change_the_execution_digest(tmp_path) -> None:
    adapter = HealthAdapter("degraded")
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=adapter, clock=FakeClock()
    )
    try:
        before = container.registry.get(MODEL["id"], MODEL["version"]).digest()
        asyncio.run(container.refresh_availability())
        after = container.registry.get(MODEL["id"], MODEL["version"]).digest()
        assert after == before
    finally:
        container.close()


class BoundAdapter(FakeAdapter):
    def runtime_binding(self) -> dict[str, object]:
        return {
            "backend_id": "mock",
            "unit": "creation-gpu-worker.service",
            "device_uuid": "GPU-0000",
            "base_url": "http://127.0.0.1:8321",
        }


def _bound_config(runtime: dict) -> dict:
    return {
        "profiles": {
            "mock": {
                "backends": {"mock": {"type": "mock", "enabled": True}},
                "runtime": runtime,
            }
        }
    }


def test_managed_example_accepts_a_cpu_mock_backend(tmp_path) -> None:
    settings = load_settings(
        config_path=REPO_ROOT / "config" / "managed.example.yaml",
        profile="managed",
        data_dir=tmp_path / "data",
    )
    runtime = build_runtime(settings.runtime, build_adapters(settings.backends))
    # Config parsing must not demand a GPU unit for the CPU mock backend.
    runtime._configure()
    assert runtime.unit_bindings["mock"][0] is None
    assert runtime.unit_bindings["stable-audio"][0] == "creation-stable-audio.service"


def test_enabled_backend_requires_a_dedicated_unit(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config({"mode": "fake", "simulated": True}),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
    finally:
        container.close()


def test_complete_binding_is_accepted(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(
            {
                "mode": "fake",
                "simulated": True,
                "units": {"mock": "creation-gpu-worker.service"},
                "backends": {
                    "mock": {
                        "unit": "creation-gpu-worker.service",
                        "device_uuid": "GPU-0000",
                        "endpoint": "http://127.0.0.1:8321",
                    }
                },
            }
        ),
    )
    try:
        # A single complete binding is accepted.
        container.validate_backend_bindings()
    finally:
        container.close()


def test_binding_mismatch_with_the_adapter_is_rejected(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(
            {
                "mode": "fake",
                "simulated": True,
                "units": {"mock": "creation-gpu-worker.service"},
                "backends": {
                    "mock": {
                        "unit": "creation-gpu-worker.service",
                        "device_uuid": "GPU-9999",
                        "endpoint": "http://127.0.0.1:8321",
                    }
                },
            }
        ),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
    finally:
        container.close()
