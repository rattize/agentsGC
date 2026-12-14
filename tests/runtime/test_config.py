"""Runtime configuration: defaults, unknown keys and the deferred fault."""

from __future__ import annotations

from pathlib import Path

import pytest

from studio.contracts.runtime import RuntimeFault
from studio.runtime import build_runtime
from studio.runtime.config import ConfigError, default_lock_path, parse_settings
from studio.runtime.runtime import RuntimeService
from tests.runtime.conftest import make_harness


def test_defaults_match_the_lifecycle_document() -> None:
    settings = parse_settings({"mode": "fake"})

    assert settings.idle_seconds == 60.0
    assert settings.thermal_limit_c == 80.0
    assert settings.thermal_release_c == 75.0
    assert settings.stop_grace_seconds == 15.0
    assert settings.recovery_grace_seconds == 10.0
    assert settings.warm_vram_headroom_mib == 1024
    assert settings.sample_interval_seconds == 2.0
    assert settings.failure_threshold == 3
    assert settings.stale_sample_seconds == 6.0
    assert settings.simulated is True


def test_unknown_keys_are_ignored() -> None:
    settings = parse_settings(
        {"mode": "fake", "simulated": True, "note": "operator reminder", "total_mib": 8192}
    )

    assert settings.total_mib == 8192
    assert settings.mode == "fake"


def test_fake_observer_inputs_are_optional() -> None:
    settings = parse_settings({"mode": "fake", "free_mib": 1024, "temperature_c": 61})

    assert settings.free_mib == 1024
    assert settings.temperature_c == 61
    assert settings.total_mib is None


@pytest.mark.parametrize(
    "mapping",
    [
        {"mode": "cuda"},
        {"idle_seconds": "sixty"},
        {"idle_seconds": True},
        {"idle_seconds": -1},
        {"thermal_limit_c": "hot"},
        {"thermal_limit_c": 70, "thermal_release_c": 75},
        {"warm_vram_headroom_mib": 1.5},
        {"unit": ""},
        {"known_units": "worker"},
        {"known_units": [1]},
        {"sample_interval_seconds": 0},
        {"failure_threshold": 0},
        {"lock_path": 42},
        {"unit_scope": "root"},
    ],
)
def test_invalid_configuration_is_rejected(mapping: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        parse_settings(mapping)


def test_nvml_mode_requires_a_managed_unit() -> None:
    with pytest.raises(ConfigError):
        parse_settings({"mode": "nvml", "device_uuid": "GPU-1"})

    settings = parse_settings({"mode": "nvml", "device_uuid": "GPU-1", "unit": "worker"})
    assert settings.primary_unit == "worker"
    assert settings.simulated is False


def test_real_mode_lock_path_is_host_wide() -> None:
    settings = parse_settings({"mode": "nvml", "unit": "worker", "lock_path": "/run/lock/gpu"})
    assert settings.lock_path == Path("/run/lock/gpu")

    assert default_lock_path("nvml").name == "gpu.lock"


def test_factory_never_validates_so_start_reports_the_fault(tmp_path: Path) -> None:
    runtime = build_runtime({"mode": "fake", "idle_seconds": "nope"}, {})
    assert isinstance(runtime, RuntimeService)


async def test_start_raises_internal_for_a_bad_setting(tmp_path: Path) -> None:
    harness = make_harness(tmp_path, idle_seconds="sixty")

    with pytest.raises(RuntimeFault) as excinfo:
        await harness.runtime.start()

    assert excinfo.value.code == "INTERNAL"
    assert excinfo.value.public_message == "Runtime configuration is invalid"


async def test_factory_composition_uses_fake_defaults() -> None:
    runtime = build_runtime({"mode": "fake", "total_mib": 8192, "free_mib": 4096}, {})
    await runtime.start()
    try:
        document = await runtime.status()
    finally:
        await runtime.close()

    assert document["simulated"] is True
    assert document["state"] == "IDLE"
    assert document["total_mib"] == 8192
    assert document["free_mib"] == 4096
