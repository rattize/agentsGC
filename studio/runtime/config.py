"""Runtime configuration.

The composition root passes the ``runtime:`` mapping of the operator YAML to
:func:`studio.runtime.build_runtime`.  Parsing happens in :meth:`Runtime.start`
so a mistyped value becomes a public ``INTERNAL`` fault instead of an import or
construction failure.

Unknown keys are ignored on purpose: operators add notes and future options to
the same block and a single Core release must keep reading older files.
"""

from __future__ import annotations

import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

MODES = ("fake", "nvml")
SCOPES = ("user", "system")


class ConfigError(ValueError):
    """The ``runtime:`` mapping cannot be interpreted."""


@dataclass(frozen=True)
class RuntimeSettings:
    """Validated runtime settings with defaults applied."""

    mode: str
    device_uuid: str | None
    lock_path: Path
    units: tuple[str, ...]
    unit_scope: str = "user"
    idle_seconds: float = 60.0
    thermal_limit_c: float = 80.0
    thermal_release_c: float = 75.0
    stop_grace_seconds: float = 15.0
    recovery_grace_seconds: float = 10.0
    cancel_grace_seconds: float = 10.0
    warm_vram_headroom_mib: int = 1024
    sample_interval_seconds: float = 2.0
    stale_sample_seconds: float = 6.0
    failure_threshold: int = 3
    total_mib: int | None = None
    free_mib: int | None = None
    temperature_c: int | None = None

    @property
    def simulated(self) -> bool:
        """True when the observer is a local fake, never a physical GPU."""

        return self.mode == "fake"

    @property
    def primary_unit(self) -> str | None:
        return self.units[0] if self.units else None


def default_lock_path(mode: str) -> Path:
    """Host lock shared by every profile of one Studio installation.

    The real path is configured explicitly by the operator.  The fallbacks keep
    development profiles usable: fake mode is per-process so parallel test runs
    in separate worktrees cannot collide, while a real GPU uses one host-wide
    path that a second Core must lose against.
    """

    configured = os.environ.get("CREATION_GPU_LOCK")
    if configured:
        return Path(configured)
    if mode == "fake":
        return Path(tempfile.gettempdir()) / f"creation-studio-fake-{os.getpid()}.lock"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "creation-studio" / "gpu.lock"
    return Path(tempfile.gettempdir()) / "creation-studio-gpu.lock"


def _number(raw: Mapping[str, object], key: str, default: float, *, minimum: float = 0.0) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(key)
    number = float(value)
    if not math.isfinite(number) or number < minimum:
        raise ConfigError(key)
    return number


def _integer(raw: Mapping[str, object], key: str, default: int, *, minimum: int = 0) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(key)
    if value < minimum:
        raise ConfigError(key)
    return value


def _optional_integer(raw: Mapping[str, object], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(key)
    return value


def _text(raw: Mapping[str, object], key: str, *, default: str | None = None) -> str | None:
    value = raw.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(key)
    return value.strip()


def _names(raw: Mapping[str, object]) -> tuple[str, ...]:
    single = _text(raw, "unit")
    known = raw.get("known_units")
    names: list[str] = []
    if single is not None:
        names.append(single)
    if known is not None:
        if isinstance(known, str) or not isinstance(known, Sequence):
            raise ConfigError("known_units")
        for item in known:
            if not isinstance(item, str) or not item.strip():
                raise ConfigError("known_units")
            if item.strip() not in names:
                names.append(item.strip())
    return tuple(names)


def parse_settings(raw: Mapping[str, object]) -> RuntimeSettings:
    """Validate ``raw`` and apply defaults.  Raises :class:`ConfigError`."""

    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ConfigError("runtime")

    mode = _text(raw, "mode", default="fake") or "fake"
    if mode not in MODES:
        raise ConfigError("mode")
    scope = _text(raw, "unit_scope", default="user") or "user"
    if scope not in SCOPES:
        raise ConfigError("unit_scope")

    lock_value = _text(raw, "lock_path")
    lock_path = Path(lock_value) if lock_value is not None else default_lock_path(mode)

    thermal_limit = _number(raw, "thermal_limit_c", 80.0)
    thermal_release = _number(raw, "thermal_release_c", 75.0)
    if thermal_release > thermal_limit:
        raise ConfigError("thermal_release_c")

    units = _names(raw)
    if mode == "nvml" and not units:
        # A physical GPU is only releasable through a managed unit; refusing the
        # configuration is safer than silently keeping a worker warm forever.
        raise ConfigError("unit")

    return RuntimeSettings(
        mode=mode,
        device_uuid=_text(raw, "device_uuid"),
        lock_path=lock_path,
        units=units,
        unit_scope=scope,
        idle_seconds=_number(raw, "idle_seconds", 60.0),
        thermal_limit_c=thermal_limit,
        thermal_release_c=thermal_release,
        stop_grace_seconds=_number(raw, "stop_grace_seconds", 15.0),
        recovery_grace_seconds=_number(raw, "recovery_grace_seconds", 10.0),
        cancel_grace_seconds=_number(raw, "cancel_grace_seconds", 10.0),
        warm_vram_headroom_mib=_integer(raw, "warm_vram_headroom_mib", 1024),
        sample_interval_seconds=_number(raw, "sample_interval_seconds", 2.0, minimum=0.01),
        stale_sample_seconds=_number(raw, "stale_sample_seconds", 6.0),
        failure_threshold=_integer(raw, "failure_threshold", 3, minimum=1),
        total_mib=_optional_integer(raw, "total_mib"),
        free_mib=_optional_integer(raw, "free_mib"),
        temperature_c=_optional_integer(raw, "temperature_c"),
    )
