"""Typed settings loading for Creation Studio.

The operator-facing configuration is a single YAML document.  Only token
*digests* are stored in it; plaintext tokens live in a client-only secrets file
(see ``docs/SECURITY.md`` and ``config/tokens.example``).

Profiles:

``mock``
    Real control plane with deterministic mock adapters.  Built-in fixture
    principals are injected so the development commands work without any
    configuration file.
``fake-api``
    Test-only contract-shaped API.  Same built-in fixtures, no database jobs.
``managed``
    Operator configuration.  Requires an explicit configuration file; no
    built-in principals or backends are provided.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

Role = Literal["operator", "agent"]
PROFILE_NAMES = ("mock", "fake-api", "managed")
STABLE_AUDIO_PROTOCOLS = ("native", "extended")
_STABLE_AUDIO_DRIVERS = frozenset({"stable-audio", "stable_audio"})

SCOPES: dict[str, frozenset[str]] = {
    "operator": frozenset({"read", "generate", "asset:write", "asset:delete", "session"}),
    "agent": frozenset({"read", "generate", "asset:write"}),
}

#: Deterministic fixture tokens.  They are only installed by the ``mock`` and
#: ``fake-api`` profiles and are never accepted by ``managed``.
FIXTURE_TOKENS: Mapping[str, str] = {
    "operator": "fixture-operator-token-0000000000000001",
    "bot": "fixture-agent-token-00000000000000001",
}


class ConfigError(RuntimeError):
    """Raised when the operator configuration is unusable."""


def token_digest(token: str) -> str:
    """Return the fixed-length SHA-256 digest stored in configuration."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Project:
    id: str
    name: str


@dataclass(frozen=True)
class Principal:
    id: str
    role: Role
    scopes: frozenset[str]
    token_sha256: str
    projects: frozenset[str]


@dataclass(frozen=True)
class AuthSettings:
    principals: tuple[Principal, ...]
    session_ttl_seconds: int = 12 * 60 * 60
    allowed_origins: tuple[str, ...] = ()
    cookie_secure: bool = False
    login_per_minute: int = 10

    def authenticate(self, token: str) -> Principal | None:
        """Constant-time comparison across every configured principal."""
        if not token or len(token) < 32:
            return None
        digest = token_digest(token)
        found: Principal | None = None
        for principal in self.principals:
            if hmac.compare_digest(digest, principal.token_sha256):
                found = principal
        return found


@dataclass(frozen=True)
class LimitsSettings:
    queue_total: int = 64
    queue_per_principal: int = 16
    generate_per_minute: int = 30
    import_per_minute: int = 10
    json_body_bytes: int = 64 * 1024
    upload_bytes: int = 256 * 1024 * 1024
    gpu_wait_seconds: int = 30 * 60
    max_artifacts: int = 8
    max_job_bytes: int = 512 * 1024 * 1024
    store_bytes: int = 50 * 1024**3
    reserve_bytes: int = 2 * 1024**3


@dataclass(frozen=True)
class Settings:
    profile: str
    data_dir: Path
    projects: tuple[Project, ...]
    auth: AuthSettings
    limits: LimitsSettings
    backends: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    runtime: Mapping[str, object] = field(default_factory=dict)
    models: tuple[Mapping[str, object], ...] = ()
    cursor_secret: bytes | None = None
    allowed_hosts: tuple[str, ...] = ()
    raw: Mapping[str, object] = field(default_factory=dict)

    def project(self, project_id: str) -> Project | None:
        for project in self.projects:
            if project.id == project_id:
                return project
        return None

    def principal(self, principal_id: str) -> Principal | None:
        for principal in self.auth.principals:
            if principal.id == principal_id:
                return principal
        return None

    def may_read(self, principal: Principal, project_id: str) -> bool:
        return "read" in principal.scopes and project_id in principal.projects

    def may_generate(self, principal: Principal, project_id: str) -> bool:
        return "generate" in principal.scopes and project_id in principal.projects


def _fixture_principals(projects: tuple[Project, ...]) -> tuple[Principal, ...]:
    project_ids = frozenset(project.id for project in projects)
    principals = []
    for principal_id, role in (("operator", "operator"), ("bot", "agent")):
        principals.append(
            Principal(
                id=principal_id,
                role=role,  # type: ignore[arg-type]
                scopes=SCOPES[role],
                token_sha256=token_digest(FIXTURE_TOKENS[principal_id]),
                projects=project_ids,
            )
        )
    return tuple(principals)


def _as_mapping(value: object, what: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{what} must be a mapping")
    return value


def _as_int(value: object, what: str, *, minimum: int = 1) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ConfigError(f"{what} must be an integer >= {minimum}")
    return value


def _parse_projects(raw: object, profile: str) -> tuple[Project, ...]:
    if raw is None:
        if profile in ("mock", "fake-api"):
            return (Project(id="demo", name="Demo Project"),)
        raise ConfigError("projects must be a non-empty list")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("projects must be a non-empty list")
    projects: list[Project] = []
    seen: set[str] = set()
    for item in raw:
        entry = _as_mapping(item, "project")
        project_id = entry.get("id")
        name = entry.get("name")
        if not isinstance(project_id, str) or not project_id:
            raise ConfigError("project.id must be a non-empty string")
        if not isinstance(name, str) or not name:
            raise ConfigError(f"project {project_id} needs a name")
        if project_id in seen:
            raise ConfigError(f"duplicate project {project_id}")
        seen.add(project_id)
        projects.append(Project(id=project_id, name=name))
    return tuple(projects)


def _parse_principals(raw: object, projects: tuple[Project, ...]) -> tuple[Principal, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError("auth.principals must be a non-empty list")
    project_ids = {project.id for project in projects}
    principals: list[Principal] = []
    seen: set[str] = set()
    for item in raw:
        entry = _as_mapping(item, "principal")
        principal_id = entry.get("id")
        role = entry.get("role")
        digest = entry.get("token_sha256")
        if not isinstance(principal_id, str) or not principal_id:
            raise ConfigError("principal.id must be a non-empty string")
        if principal_id in seen:
            raise ConfigError(f"duplicate principal {principal_id}")
        seen.add(principal_id)
        if role not in SCOPES:
            raise ConfigError(f"principal {principal_id} has unknown role {role!r}")
        if not isinstance(digest, str) or len(digest) != 64:
            raise ConfigError(
                f"principal {principal_id} needs a 64 character token_sha256 digest"
            )
        try:
            int(digest, 16)
        except ValueError as exc:
            raise ConfigError(
                f"principal {principal_id} token_sha256 is not hexadecimal"
            ) from exc
        scopes = entry.get("scopes", sorted(SCOPES[role]))
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise ConfigError(f"principal {principal_id} scopes must be a string list")
        unknown = set(scopes) - SCOPES[role]
        if unknown:
            raise ConfigError(
                f"principal {principal_id} requests scopes outside its role: "
                f"{sorted(unknown)}"
            )
        membership = entry.get("projects", sorted(project_ids))
        if not isinstance(membership, list) or not all(isinstance(p, str) for p in membership):
            raise ConfigError(f"principal {principal_id} projects must be a string list")
        unknown_projects = set(membership) - project_ids
        if unknown_projects:
            raise ConfigError(
                f"principal {principal_id} references unknown projects "
                f"{sorted(unknown_projects)}"
            )
        principals.append(
            Principal(
                id=principal_id,
                role=role,  # type: ignore[arg-type]
                scopes=frozenset(scopes),
                token_sha256=digest.lower(),
                projects=frozenset(membership),
            )
        )
    return tuple(principals)


def _parse_auth(raw: object, projects: tuple[Project, ...], profile: str) -> AuthSettings:
    entry = _as_mapping(raw, "auth") if raw is not None else {}
    if "principals" in entry:
        principals = _parse_principals(entry["principals"], projects)
    elif profile in ("mock", "fake-api"):
        principals = _fixture_principals(projects)
    else:
        raise ConfigError("managed profile requires auth.principals")
    origins_raw = entry.get("allowed_origins", [])
    if not isinstance(origins_raw, list) or not all(isinstance(o, str) for o in origins_raw):
        raise ConfigError("auth.allowed_origins must be a string list")
    return AuthSettings(
        principals=principals,
        session_ttl_seconds=_as_int(
            entry.get("session_ttl_seconds", 12 * 60 * 60), "auth.session_ttl_seconds"
        ),
        allowed_origins=tuple(origins_raw),
        cookie_secure=bool(entry.get("cookie_secure", False)),
        login_per_minute=_as_int(
            entry.get("login_per_minute", 10), "auth.login_per_minute"
        ),
    )


def _parse_limits(raw: object) -> LimitsSettings:
    entry = _as_mapping(raw, "limits") if raw is not None else {}
    defaults = LimitsSettings()
    values = {}
    for name in LimitsSettings.__dataclass_fields__:
        values[name] = _as_int(entry.get(name, getattr(defaults, name)), f"limits.{name}")
    return LimitsSettings(**values)


def _parse_models(raw: object) -> tuple[Mapping[str, object], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("models must be a list")
    models: list[Mapping[str, object]] = []
    for item in raw:
        entry = _as_mapping(item, "model")
        if "id" not in entry or "version" not in entry:
            raise ConfigError("declared models need id and version")
        models.append(entry)
    return tuple(models)


def _is_stable_audio_backend(backend_id: str, body: Mapping[str, object]) -> bool:
    backend_type = body.get("type")
    if backend_type not in ("http", "stable-audio"):
        return False
    if backend_type == "stable-audio":
        return True
    driver = body.get("driver", backend_id)
    return isinstance(driver, str) and driver in _STABLE_AUDIO_DRIVERS


def _parse_backends(raw: object, profile: str) -> Mapping[str, Mapping[str, object]]:
    if raw is None:
        if profile in ("mock", "fake-api"):
            return {"mock": {"type": "mock"}}
        return {}
    entry = _as_mapping(raw, "backends")
    parsed: dict[str, Mapping[str, object]] = {}
    for backend_id, value in entry.items():
        if not isinstance(backend_id, str):
            raise ConfigError("backend ids must be strings")
        body = _as_mapping(value, f"backends.{backend_id}")
        if "type" not in body:
            raise ConfigError(f"backends.{backend_id} needs a type")
        if _is_stable_audio_backend(backend_id, body) and "protocol" in body:
            protocol = body["protocol"]
            if not isinstance(protocol, str) or protocol not in STABLE_AUDIO_PROTOCOLS:
                raise ConfigError(
                    f"backends.{backend_id}.protocol must be 'native' or 'extended'"
                )
        parsed[backend_id] = body
    return parsed


def _default_runtime(data_dir: Path, profile: str) -> Mapping[str, object]:
    if profile in ("mock", "fake-api"):
        return {
            "mode": "fake",
            "simulated": True,
            "device_uuid": "fake-gpu-0000",
            "lock_path": str(data_dir / "gpu.lock"),
            "idle_seconds": 60,
            "total_mib": 24576,
            "free_mib": 24000,
            "temperature_c": 50,
        }
    return {}


def _merge(base: Mapping[str, object], override: Mapping[str, object]) -> dict[str, object]:
    merged = dict(base)
    merged.update(override)
    return merged


def load_settings(
    *,
    config_path: Path | None = None,
    profile: str | None = None,
    data_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Load settings for ``profile``.

    ``CREATION_PROFILE``, ``CREATION_CONFIG`` and ``CREATION_DATA_DIR`` are used
    when the explicit arguments are omitted.
    """
    env = os.environ if environ is None else environ
    profile = profile or env.get("CREATION_PROFILE", "mock")
    if profile not in PROFILE_NAMES:
        raise ConfigError(f"unknown profile {profile!r}; expected one of {PROFILE_NAMES}")
    data_dir = Path(data_dir or env.get("CREATION_DATA_DIR", "var"))
    config_path = Path(config_path or env.get("CREATION_CONFIG", "config/studio.yaml"))

    document: dict[str, object] = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if loaded is not None and not isinstance(loaded, dict):
            raise ConfigError("configuration root must be a mapping")
        document = dict(loaded or {})
    elif profile == "managed":
        raise ConfigError(f"managed profile requires a configuration file at {config_path}")

    profiles = document.get("profiles")
    overrides: dict[str, object] = {}
    if profiles is not None:
        if not isinstance(profiles, dict):
            raise ConfigError("profiles must be a mapping")
        selected = profiles.get(profile)
        if selected is not None:
            overrides = dict(_as_mapping(selected, f"profiles.{profile}"))
    elif document.get("profile") not in (None, profile) and profile == "managed":
        raise ConfigError(
            f"configuration declares profile {document.get('profile')!r}, not {profile!r}"
        )

    effective = _merge(
        {key: value for key, value in document.items() if key != "profiles"}, overrides
    )
    projects = _parse_projects(effective.get("projects"), profile)
    auth = _parse_auth(effective.get("auth"), projects, profile)
    limits = _parse_limits(effective.get("limits"))
    backends = _parse_backends(effective.get("backends"), profile)
    runtime = dict(_default_runtime(data_dir, profile))
    runtime.update(_as_mapping(effective.get("runtime", {}), "runtime"))
    models = _parse_models(effective.get("models"))

    secret = effective.get("cursor_secret")
    cursor_secret: bytes | None = None
    if secret is not None:
        if not isinstance(secret, str) or len(secret) < 32:
            raise ConfigError("cursor_secret must be a hexadecimal string of at least 32 chars")
        try:
            cursor_secret = bytes.fromhex(secret)
        except ValueError as exc:
            raise ConfigError("cursor_secret must be hexadecimal") from exc

    hosts_raw = effective.get("allowed_hosts")
    if hosts_raw is None:
        if profile in ("mock", "fake-api"):
            allowed_hosts = ("127.0.0.1", "localhost", "testserver")
        else:
            allowed_hosts = ()
    elif isinstance(hosts_raw, list) and all(isinstance(host, str) for host in hosts_raw):
        allowed_hosts = tuple(hosts_raw)
    else:
        raise ConfigError("allowed_hosts must be a string list")
    if profile == "managed":
        # Cookie writes fail closed: a managed deployment must name its exact
        # Host and Origin instead of inheriting development defaults.
        if not allowed_hosts:
            raise ConfigError("managed profile requires a non-empty allowed_hosts list")
        if not auth.allowed_origins:
            raise ConfigError("managed profile requires a non-empty auth.allowed_origins list")

    return Settings(
        profile=profile,
        data_dir=data_dir,
        projects=projects,
        auth=auth,
        limits=limits,
        backends=backends,
        runtime=runtime,
        models=models,
        cursor_secret=cursor_secret,
        allowed_hosts=allowed_hosts,
        raw=effective,
    )


def main(argv: list[str] | None = None) -> int:
    """Operator helper: read a token from stdin and print its digest.

    ``printf '%s' "$TOKEN" | python -m studio.core.config digest``
    """
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["digest"]:
        token = sys.stdin.read().strip()
        if not token:
            print("digest requires a token on stdin", file=sys.stderr)
            return 2
        print(token_digest(token))
        return 0
    print(
        "usage: printf '%s' \"$TOKEN\" | python -m studio.core.config digest",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "AuthSettings",
    "ConfigError",
    "FIXTURE_TOKENS",
    "LimitsSettings",
    "PROFILE_NAMES",
    "Principal",
    "Project",
    "SCOPES",
    "STABLE_AUDIO_PROTOCOLS",
    "Settings",
    "load_settings",
    "token_digest",
]
