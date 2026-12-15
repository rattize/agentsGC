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


class ColdStartAdapter(HealthAdapter):
    """Offline adapter that proves its dedicated unit can be cold-started."""

    def __init__(self, *, ready: bool = True, status: str = "offline") -> None:
        super().__init__(status)
        self.ready = ready

    def cold_start_ready(self) -> bool:
        return self.ready


def test_offline_cold_start_ready_keeps_the_model_ready(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=ColdStartAdapter(ready=True),
        clock=FakeClock(),
    )
    try:
        asyncio.run(container.refresh_availability())
        model = container.registry.get(MODEL["id"], MODEL["version"])
        assert model.availability == "ready"
        assert container.backend_health["mock"] == "offline"
    finally:
        container.close()


def test_offline_without_the_cold_start_proof_is_unhealthy(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=ColdStartAdapter(ready=False),
        clock=FakeClock(),
    )
    try:
        asyncio.run(container.refresh_availability())
        assert container.registry.get(MODEL["id"], MODEL["version"]).availability == "unhealthy"
    finally:
        container.close()


def test_degraded_health_is_unhealthy_even_with_the_cold_start_proof(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=ColdStartAdapter(ready=True, status="degraded"),
        clock=FakeClock(),
    )
    try:
        asyncio.run(container.refresh_availability())
        assert container.registry.get(MODEL["id"], MODEL["version"]).availability == "unhealthy"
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


class RemoteEndpointAdapter(BoundAdapter):
    """Declares the same non-loopback endpoint the configuration uses."""

    def runtime_binding(self) -> dict[str, object]:
        info = dict(super().runtime_binding())
        info["base_url"] = "http://fixture-not-loopback.invalid:8321"
        return info


def _bound_config(runtime: dict) -> dict:
    return {
        "profiles": {
            "mock": {
                "backends": {"mock": {"type": "mock", "enabled": True}},
                "runtime": runtime,
            }
        }
    }


def _bound_runtime(**overrides: object) -> dict:
    """A self-consistent ownership binding: one unit, one device, one endpoint."""

    runtime: dict[str, object] = {
        "mode": "fake",
        "simulated": True,
        "device_uuid": "GPU-0000",
        "units": {"mock": "creation-gpu-worker.service"},
        "backends": {
            "mock": {
                "unit": "creation-gpu-worker.service",
                "device_uuid": "GPU-0000",
                "endpoint": "http://127.0.0.1:8321",
            }
        },
    }
    runtime.update(overrides)
    return runtime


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
        config=_bound_config(_bound_runtime()),
    )
    try:
        # A single complete binding is accepted.
        container.validate_backend_bindings()
        assert container.invalid_backends == frozenset()
    finally:
        container.close()


def test_binding_mismatch_with_the_adapter_is_rejected(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(
            _bound_runtime(
                backends={
                    "mock": {
                        "unit": "creation-gpu-worker.service",
                        "device_uuid": "GPU-9999",
                        "endpoint": "http://127.0.0.1:8321",
                    }
                }
            )
        ),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
        assert container.invalid_backends == frozenset({"mock"})
    finally:
        container.close()


def test_binding_mismatch_on_the_unit_is_rejected_and_recorded(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(
            _bound_runtime(
                # Runtime's own map is self-consistent, so only the adapter
                # cross-check can catch the different unit.
                units={"mock": "creation-other-worker.service"},
                backends={
                    "mock": {
                        "unit": "creation-other-worker.service",
                        "device_uuid": "GPU-0000",
                        "endpoint": "http://127.0.0.1:8321",
                    }
                },
            )
        ),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
        assert container.invalid_backends == frozenset({"mock"})
    finally:
        container.close()


def test_binding_device_must_match_the_global_runtime_device(tmp_path) -> None:
    """S03: the observer/lock identity and the binding must name one GPU."""

    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(_bound_runtime(device_uuid="GPU-observed")),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
        assert container.invalid_backends == frozenset({"mock"})
    finally:
        container.close()


def test_a_bound_gpu_requires_a_global_device_uuid(tmp_path) -> None:
    """A per-backend UUID alone is not the identity the observer/lock use."""

    runtime = _bound_runtime(device_uuid=None)
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=BoundAdapter(),
        clock=FakeClock(),
        config=_bound_config(runtime),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
        assert container.invalid_backends == frozenset({"mock"})
    finally:
        container.close()


def test_a_non_loopback_endpoint_is_rejected_before_any_probe(tmp_path) -> None:
    """S02: matching config and adapter declarations are still not enough."""

    runtime = _bound_runtime(
        backends={
            "mock": {
                "unit": "creation-gpu-worker.service",
                "device_uuid": "GPU-0000",
                "endpoint": "http://fixture-not-loopback.invalid:8321",
            }
        }
    )
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=RemoteEndpointAdapter(),
        clock=FakeClock(),
        config=_bound_config(runtime),
    )
    try:
        with pytest.raises(ConfigError):
            container.validate_backend_bindings()
        assert container.invalid_backends == frozenset({"mock"})
    finally:
        container.close()


def test_invalidate_gpu_backends_keeps_cpu_lanes(tmp_path) -> None:
    """A failed Runtime.start only disables GPU work."""

    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=FakeAdapter(lane="cpu"),
        clock=FakeClock(),
    )
    try:
        assert container.invalidate_gpu_backends() == frozenset()
        assert container.invalid_backends == frozenset()
    finally:
        container.close()


class CatalogAdapter(FakeAdapter):
    """A local declaration plus the ``last_health`` snapshot G2 reads."""

    def __init__(self, *, maximum: float = 10.0) -> None:
        super().__init__()
        self.maximum = maximum
        self.health_calls = 0
        self.last_health: dict[str, object] | None = None

    def describe(self):
        documents = []
        for document in super().describe():
            refreshed = dict(document)
            refreshed["input_schema"] = {
                "type": "object",
                "properties": {
                    "steps": {"type": "integer", "minimum": 1, "maximum": self.maximum}
                },
            }
            documents.append(refreshed)
        return tuple(documents)

    async def health(self) -> str:
        self.health_calls += 1
        return "ok"


def test_refresh_catalog_uses_local_snapshots_without_probing(tmp_path) -> None:
    """The G2 interface: a load's observed bound reaches the catalogue at once."""

    adapter = CatalogAdapter(maximum=10.0)
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=adapter, clock=FakeClock()
    )
    try:
        asyncio.run(container.refresh_availability())
        probes = adapter.health_calls
        assert container.backend_health["mock"] == "ok"

        # The adapter observed a smaller upstream limit during load; no health
        # probe happens here, only the local describe()/last_health snapshot.
        adapter.maximum = 3.0
        adapter.last_health = {"status": "degraded"}
        container.refresh_catalog()

        assert adapter.health_calls == probes
        model = container.registry.get("mock-image", "1")
        assert model.input_schema["properties"]["steps"]["maximum"] == 3.0
        assert container.backend_health["mock"] == "degraded"
        assert model.availability == "unhealthy"
    finally:
        container.close()


def test_refresh_catalog_never_revives_an_invalid_backend(tmp_path) -> None:
    adapter = CatalogAdapter()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=adapter, clock=FakeClock()
    )
    try:
        container.invalid_backends = frozenset({"mock"})
        adapter.last_health = {"status": "ok"}
        container.refresh_catalog()

        assert adapter.health_calls == 0
        assert container.backend_health["mock"] == "offline"
        assert container.registry.get("mock-image", "1").availability == "unhealthy"
    finally:
        container.close()
