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
from urllib.parse import urlsplit

MODES = ("fake", "nvml")
EXTERNAL_COMPUTE_POLICIES = ("strict", "shared")
SCOPES = ("user", "system")
LANES = ("gpu", "cpu", "remote")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConfigError(ValueError):
    """The ``runtime:`` mapping cannot be interpreted."""


@dataclass(frozen=True)
class BackendBinding:
    """A backend/profile is bound to exactly one unit, device and endpoint.

    ``unit`` is ``None`` for a ``cpu``/``remote`` backend: such a profile never
    touches the GPU and therefore has no managed unit to stop.
    """

    backend_id: str
    unit: str | None
    device_uuid: str | None
    endpoint: str | None = None
    lane: str = "gpu"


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
    external_compute_policy: str = "strict"
    failure_threshold: int = 3
    total_mib: int | None = None
    free_mib: int | None = None
    temperature_c: int | None = None
    bindings: tuple[BackendBinding, ...] = ()

    @property
    def simulated(self) -> bool:
        """True when the observer is a local fake, never a physical GPU."""

        return self.mode == "fake"

    @property
    def primary_unit(self) -> str | None:
        return self.units[0] if self.units else None

    def binding(self, backend_id: str) -> BackendBinding | None:
        for item in self.bindings:
            if item.backend_id == backend_id:
                return item
        return None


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
    """Every operator-registered managed unit (the immutable allowlist)."""

    single = _text(raw, "unit")
    known = raw.get("known_units")
    units = raw.get("units")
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
    if units is not None:
        if isinstance(units, Mapping):
            for backend_id, unit in units.items():
                if not isinstance(backend_id, str) or not backend_id.strip():
                    raise ConfigError("units")
                if not isinstance(unit, str) or not unit.strip():
                    raise ConfigError("units")
                if unit.strip() not in names:
                    names.append(unit.strip())
        elif isinstance(units, (str, Sequence)):
            for item in units:
                if not isinstance(item, str) or not item.strip():
                    raise ConfigError("units")
                if item.strip() not in names:
                    names.append(item.strip())
        else:
            raise ConfigError("units")
    return tuple(names)


def _unit_map(raw: Mapping[str, object]) -> dict[str, str]:
    """``units: {backend_id: unit_name}`` declares a backend → unit binding."""

    units = raw.get("units")
    if not isinstance(units, Mapping):
        return {}
    mapping: dict[str, str] = {}
    for backend_id, unit in units.items():
        if not isinstance(backend_id, str) or not backend_id.strip():
            raise ConfigError("units")
        if not isinstance(unit, str) or not unit.strip():
            raise ConfigError("units")
        mapping[backend_id.strip()] = unit.strip()
    return mapping


def loopback_endpoint(value: object) -> str | None:
    """Return the normalised loopback endpoint, or ``None`` when it is not local.

    A managed GPU backend is only ever reached through a fixed loopback URL with
    an explicit port: anything else would leave the host.  Core reuses this
    predicate in its preflight so a rejected endpoint is refused *before* any
    HTTP client, health probe or unit action (S02).
    """

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        # A malformed authority/port is not a usable endpoint.
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if parts.hostname not in LOOPBACK_HOSTS:
        return None
    if port is None:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return text


def _endpoint(value: object) -> str | None:
    """A well-formed fixed HTTP endpoint.

    Structural validation only: whether the endpoint is *local* is a runtime
    ownership policy enforced by :meth:`RuntimeService.start` (and re-checked
    for every GPU plan), so a mistyped GPU URL cannot take the CPU lane down
    with it.  ``loopback_endpoint`` is the strict predicate Core and Runtime use
    for that policy.
    """

    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("endpoint")
    text = value.strip()
    try:
        parts = urlsplit(text)
        parts.port  # a malformed authority/port is not an endpoint
    except ValueError:
        raise ConfigError("endpoint") from None
    if parts.scheme not in {"http", "https"}:
        raise ConfigError("endpoint")
    if parts.hostname is None:
        raise ConfigError("endpoint")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("endpoint")
    return text


def _backend_entries(raw: Mapping[str, object]) -> dict[str, dict[str, object]]:
    value = raw.get("backends")
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError("backends")
    entries: dict[str, dict[str, object]] = {}
    for backend_id, entry in value.items():
        if not isinstance(backend_id, str) or not backend_id.strip():
            raise ConfigError("backends")
        if not isinstance(entry, Mapping):
            raise ConfigError("backends")
        lane = entry.get("lane", "gpu")
        if lane not in LANES:
            raise ConfigError("backends")
        unit = entry.get("unit")
        if unit is not None and (not isinstance(unit, str) or not unit.strip()):
            raise ConfigError("backends")
        device = entry.get("device_uuid")
        if device is not None and (not isinstance(device, str) or not device.strip()):
            raise ConfigError("backends")
        entries[backend_id.strip()] = {
            "unit": unit.strip() if isinstance(unit, str) else None,
            "device_uuid": device.strip() if isinstance(device, str) else None,
            "endpoint": _endpoint(entry.get("endpoint")),
            "lane": str(lane),
        }
    return entries


def _bindings(
    raw: Mapping[str, object], *, names: Sequence[str], device_uuid: str | None, mode: str
) -> tuple[BackendBinding, ...]:
    explicit = _unit_map(raw)
    entries = _backend_entries(raw)
    merged: dict[str, dict[str, object]] = {}
    for backend_id, unit in explicit.items():
        merged[backend_id] = {
            "unit": unit,
            "device_uuid": None,
            "endpoint": None,
            "lane": "gpu",
        }
    for backend_id, entry in entries.items():
        current = merged.get(backend_id, {})
        unit = entry["unit"] if entry["unit"] is not None else current.get("unit")
        if entry["unit"] is not None and current.get("unit") not in (None, entry["unit"]):
            # Two different units for one backend: ambiguous ownership.
            raise ConfigError("backends")
        merged[backend_id] = {
            "unit": unit,
            "device_uuid": entry["device_uuid"] or current.get("device_uuid"),
            "endpoint": entry["endpoint"] or current.get("endpoint"),
            "lane": entry["lane"],
        }

    known = list(names)
    bindings: list[BackendBinding] = []
    seen_units: dict[str, str] = {}
    for backend_id, entry in merged.items():
        lane = str(entry["lane"])
        unit = entry["unit"]
        if lane == "gpu":
            if unit is None:
                raise ConfigError("backends")
            if known and unit not in known:
                # An unregistered service must never become a stop target.
                raise ConfigError("backends")
            if unit in seen_units:
                raise ConfigError("backends")
            seen_units[unit] = backend_id
            if mode == "nvml" and not (entry["device_uuid"] or device_uuid):
                raise ConfigError("device_uuid")
        else:
            unit = None
        if unit is not None and unit not in known:
            known.append(unit)
        bindings.append(
            BackendBinding(
                backend_id=backend_id,
                unit=unit,
                # The declared per-backend identity is kept so ``start`` can
                # refuse a binding that names another GPU (S03).
                device_uuid=entry["device_uuid"] or device_uuid,
                endpoint=entry["endpoint"],
                lane=lane,
            )
        )
    return tuple(bindings)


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
    device_uuid = _text(raw, "device_uuid")
    bindings = _bindings(raw, names=units, device_uuid=device_uuid, mode=mode)
    for binding in bindings:
        if binding.unit is not None and binding.unit not in units:
            units = (*units, binding.unit)
    if mode == "nvml" and not units:
        # A physical GPU is only releasable through a managed unit; refusing the
        # configuration is safer than silently keeping a worker warm forever.
        raise ConfigError("unit")

    policy_value = raw.get("external_compute_policy", "strict")
    if not isinstance(policy_value, str) or not policy_value.strip():
        raise ConfigError("external_compute_policy")
    external_compute_policy = policy_value.strip()
    if external_compute_policy not in EXTERNAL_COMPUTE_POLICIES:
        raise ConfigError("external_compute_policy")

    return RuntimeSettings(
        mode=mode,
        device_uuid=device_uuid,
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
        external_compute_policy=external_compute_policy,
        failure_threshold=_integer(raw, "failure_threshold", 3, minimum=1),
        total_mib=_optional_integer(raw, "total_mib"),
        free_mib=_optional_integer(raw, "free_mib"),
        temperature_c=_optional_integer(raw, "temperature_c"),
        bindings=bindings,
    )
