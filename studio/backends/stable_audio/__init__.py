"""Stable Audio HTTP adapter.

The adapter speaks the small, non-secret contract captured in
``ops/stable-audio/openapi.fixture.yaml``.  It is disabled by default and never
contacts a service during the standard test suite: tests inject
``httpx.MockTransport``.  A real deployment requires an operator-provisioned
dedicated instance (see ``ops/stable-audio/README.md``).

Security notes:

* the bearer token is read lazily from ``token_file`` and never logged;
* redirects are disabled and the base URL is fixed;
* artifact paths are constructed from the job id and the requested format, so
  the metadata ``path``/``download_url`` fields are never followed;
* public error messages are fixed strings that never include the token, the
  prompt, upstream bodies or host paths.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import struct
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx

from studio.backends.media import media_type_for_format
from studio.backends.paths import artifact_sha256, write_artifact
from studio.backends.schemas import parameter_schema
from studio.contracts.adapter import LiteralHealth
from studio.contracts.runtime import (
    ArtifactCandidate,
    Emit,
    Plan,
    Progress,
    Result,
    RuntimeFault,
)
from studio.core.config import ConfigError as _CoreConfigError

__all__ = ["StableAudioAdapter"]

_MODEL_ID = "stable-audio"
_MODEL_VERSION = "1"
_DEFAULT_MODEL = "medium"
_MAX_DURATION = 30.0
_MIN_DURATION = 0.5
_MAX_STEPS = 32
_NATIVE_PROTOCOL = "native"
_EXTENDED_PROTOCOL = "extended"
_PROTOCOLS = (_NATIVE_PROTOCOL, _EXTENDED_PROTOCOL)
_DEFAULT_PROTOCOL = _EXTENDED_PROTOCOL
_NATIVE_MIN_SERVICE_MAX_DURATION = 0.5
_NATIVE_MAX_SERVICE_MAX_DURATION = 600.0
_NATIVE_SEED_MAX = 4294967295


class _InvalidProtocolError(_CoreConfigError, ValueError):
    """Invalid protocol at direct adapter construction (also a ValueError)."""


def _finite_number(value: object) -> float | None:
    """Return a finite float for an int/float (never bool), else ``None``."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)

_MAX_REQUEST_BYTES = 16 * 1024
_DEFAULT_MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
#: Default HTTP readiness window after a managed unit start (``readiness_seconds``).
_DEFAULT_READINESS_SECONDS = 5.0
#: Never spend the whole claim deadline waiting for the listener: collection,
#: publication and the terminal CAS still need time.
_READINESS_SAFETY_MARGIN_SECONDS = 1.0
#: Delay between readiness probes.  Short enough for a cold start, and always
#: awaited so a cancellation during the window stops cleanly.
_READINESS_POLL_SECONDS = 0.05
#: Smallest positive per-request budget.  A GET that is still issued with no
#: window left (or a sub-millisecond remainder) gets this instead of the
#: configured timeout, so it can never outlive the readiness window.
_MIN_REQUEST_TIMEOUT_SECONDS = 0.001
_TERMINAL_STATES = frozenset(
    {
        "succeeded",
        "completed",
        "done",
        "failed",
        "error",
        "cancelled",
        "canceled",
        "interrupted",
    }
)
_RUNNING_STATES = frozenset({"queued", "pending", "running", "processing", "cancelling"})
_HEALTHY_STATUSES = frozenset({"ok", "healthy", "ready"})
_MEDIA_TYPES: dict[str, tuple[str, ...]] = {
    "wav": ("audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"),
    "ogg": (
        "audio/ogg",
        "audio/x-ogg",
        "application/ogg",
        "audio/vorbis",
        "audio/opus",
    ),
}
_GENERIC_MEDIA_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})
_OGG_CAPTURE = b"OggS"
_OGG_BOS = 0x02
_OGG_EOS = 0x04
_OGG_CONTINUED = 0x01
_OGG_RESERVED = 0xF8


def _cancelled_fault() -> RuntimeFault:
    return RuntimeFault("CANCELLED", "The job was cancelled")


def _unverified_fault() -> RuntimeFault:
    return RuntimeFault("CLEANUP_UNVERIFIED", "The cancellation could not be verified")


def _quote(job_id: str) -> str:
    return quote(job_id, safe="")


def _as_float(value: object, default: float, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return default
    if number < minimum:
        return default
    return number


def _as_int(value: object, default: int, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return default
    return value


def _text_setting(settings: Mapping[str, object], key: str) -> str | None:
    value = settings.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _json_object(response: httpx.Response) -> Mapping[str, object] | None:
    try:
        document = response.json()
    except ValueError:
        return None
    if isinstance(document, Mapping):
        return document
    return None


def _media_type_matches(value: object, format_name: str) -> bool:
    """Return True when a declared media type is compatible with ``format_name``."""

    if not isinstance(value, str) or not value.strip():
        return False
    media_type = value.split(";", 1)[0].strip().lower()
    if media_type in _GENERIC_MEDIA_TYPES:
        return True
    return media_type in _MEDIA_TYPES[format_name]


def _state(document: Mapping[str, object]) -> str:
    for key in ("state", "status"):
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def _safe_stage(value: object, fallback: str) -> str:
    for candidate in (value, fallback):
        if isinstance(candidate, str):
            cleaned = "".join(
                character
                for character in candidate.strip().lower()
                if character.isascii() and (character.isalnum() or character in "_-")
            )
            if cleaned:
                return cleaned[:32]
    return "running"


@dataclass(frozen=True)
class _Parameters:
    prompt: str
    duration: float
    seed: int | None
    steps: int
    ogg: bool


@dataclass(frozen=True)
class _ArtifactMetadata:
    entries: Mapping[str, Mapping[str, object]]
    seed: int | None
    revision: str | None


@dataclass(frozen=True)
class _HealthSnapshot:
    """Result of the last readiness probe (no I/O outside ``health``/``load``).

    ``transport_refusal`` is the only retryable startup state: no HTTP response
    was received at all because the connection was refused.  ``expired`` marks a
    response that did not complete inside the readiness deadline, which is a
    readiness decision (never retried, never followed by a load).
    ``max_duration`` is the raw value this probe observed.  ``qualified`` is
    true only when that value was published together with its qualification
    (a fully ``ok`` probe or a successful load); it is not the adapter's
    current flag, which ``StableAudioAdapter.qualified`` reports.
    """

    status: Literal["ok", "degraded", "offline"]
    health_code: int | None = None
    models_code: int | None = None
    cuda_available: bool | None = None
    cached: bool | None = None
    revision: str | None = None
    max_duration: float | None = None
    model: str | None = None
    repo: str | None = None
    transport_refusal: bool = False
    expired: bool = False
    qualified: bool = False

    def as_mapping(self) -> dict[str, object]:
        return {
            "status": self.status,
            "cuda_available": self.cuda_available,
            "cached": self.cached,
            "revision": self.revision,
            "max_duration": self.max_duration,
            "model": self.model,
            "repo": self.repo,
            "health_code": self.health_code,
            "models_code": self.models_code,
            "expired": self.expired,
            "qualified": self.qualified,
        }


def _match_model_entry(
    entries: list[object],
    model_name: str,
    repo: str | None,
) -> Mapping[str, object] | None:
    """Find the configured model in the upstream catalogue.

    A configured ``model_repo`` must match exactly.  Without one the entry is
    identified by its ``name``/``model``/``id`` so an older fixture that only
    reports a name still works.  The pinned revision and cache flag are checked
    by the caller so a degraded snapshot can still report what was observed.
    """

    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        if repo is not None:
            if raw.get("repo") != repo:
                continue
        else:
            name = raw.get("name", raw.get("model", raw.get("id")))
            if isinstance(name, str) and name.strip() and name.strip() != model_name:
                continue
        return raw
    return None


class StableAudioAdapter:
    """Adapter for the operator-provisioned Stable Audio HTTP service."""

    def __init__(
        self,
        backend_id: str,
        settings: Mapping[str, object],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = dict(settings)
        protocol = (
            settings["protocol"]
            if "protocol" in settings
            else _DEFAULT_PROTOCOL
        )
        if not isinstance(protocol, str) or protocol not in _PROTOCOLS:
            # Defense in depth before any token read or HTTP client creation.
            raise _InvalidProtocolError(
                "Stable Audio protocol must be exactly 'native' or 'extended'"
            )
        self._protocol = protocol
        self._backend_id = backend_id
        self._enabled = bool(settings.get("enabled", False))
        self._model_explicit = _text_setting(settings, "model")
        self._model_name = self._model_explicit or _DEFAULT_MODEL
        self._model_repo = _text_setting(settings, "model_repo")
        self._model_revision = _text_setting(settings, "model_revision")
        self._implementation_revision = _text_setting(
            settings, "implementation_revision"
        )
        self._unit = _text_setting(settings, "unit")
        self._device_uuid = _text_setting(settings, "device_uuid")
        self._last_health: _HealthSnapshot | None = None
        base_url = settings.get("base_url")
        self._base_url = (
            base_url.rstrip("/")
            if isinstance(base_url, str) and base_url.strip()
            else None
        )
        token_file = settings.get("token_file")
        self._token_file = token_file if isinstance(token_file, str) else None
        self._token: str | None = None
        self._read_timeout = _as_float(
            settings.get("request_timeout_seconds"), 5.0, minimum=0.1
        )
        self._poll_interval = _as_float(
            settings.get("poll_interval_seconds"), 0.01, minimum=0.001
        )
        self._cancel_confirm_seconds = _as_float(
            settings.get("cancel_confirm_seconds"), 10.0, minimum=0.0
        )
        self._service_max_duration = _as_float(
            settings.get("service_max_duration"), _MAX_DURATION, minimum=0.0
        )
        self._readiness_seconds = _as_float(
            settings.get("readiness_seconds"), _DEFAULT_READINESS_SECONDS, minimum=0.0
        )
        self._observed_max_duration: float | None = None
        #: True only while the observed duration bound is verified: set together
        #: with the value by a fully ``ok`` authenticated probe or by a
        #: successful ``load`` response, cleared at the start of every load
        #: attempt.  A failed/degraded probe leaves it untouched.  ``describe``
        #: never advertises the observed bound while this is false.
        self._qualified = False
        self._timeout_seconds = _as_int(settings.get("timeout_seconds"), 600)
        self._max_artifact_bytes = _as_int(
            settings.get("max_artifact_bytes"), _DEFAULT_MAX_ARTIFACT_BYTES
        )
        self._revisions: dict[str, str] = {}
        self._jobs: dict[str, str] = {}
        self._cancelled: set[str] = set()
        self._client: httpx.AsyncClient | None = None

        if (
            self._enabled
            and self._base_url is not None
            and self._valid_base_url(self._base_url)
        ):
            try:
                self._client = httpx.AsyncClient(
                    base_url=self._base_url,
                    timeout=httpx.Timeout(
                        connect=2.0,
                        read=self._read_timeout,
                        write=self._read_timeout,
                        pool=2.0,
                    ),
                    follow_redirects=False,
                    trust_env=False,
                    transport=transport,
                )
            except (httpx.InvalidURL, ValueError):
                self._client = None

    @staticmethod
    def _valid_base_url(value: str) -> bool:
        parts = urlsplit(value)
        return (
            parts.scheme in ("http", "https")
            and bool(parts.netloc)
            and not parts.query
            and not parts.fragment
        )

    # -- catalogue ------------------------------------------------------
    @property
    def client(self) -> httpx.AsyncClient | None:
        return self._client

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def protocol(self) -> str:
        """Configured upstream protocol (``native`` or ``extended``)."""

        return self._protocol

    def _native_configuration_complete(self) -> bool:
        """Native qualification requires every explicit model/service pin."""

        return bool(
            self._model_explicit
            and self._model_repo
            and self._model_revision
            and self._implementation_revision
        )

    @property
    def backend_id(self) -> str:
        return self._backend_id

    @property
    def unit(self) -> str | None:
        """Dedicated systemd unit Runtime may stop for this backend."""

        return self._unit

    @property
    def device_uuid(self) -> str | None:
        """GPU UUID the dedicated unit is pinned to, when configured."""

        return self._device_uuid

    @property
    def base_url(self) -> str | None:
        return self._base_url

    @property
    def readiness_seconds(self) -> float:
        """Configured HTTP readiness window (``readiness_seconds``, default 5 s).

        ``load`` bounds the actual wait by the claim deadline, so this is the
        maximum, not a promise to block that long.
        """

        return self._readiness_seconds

    def runtime_binding(self) -> dict[str, object]:
        """Ownership tuple Core/Runtime must validate before enabling GPU work.

        Exactly one enabled backend maps to one dedicated unit, one GPU UUID and
        one loopback endpoint.  Core/Runtime should reject unresolved, duplicate
        or shared bindings instead of silently reusing a primary unit.
        """

        return {
            "backend_id": self._backend_id,
            "unit": self._unit,
            "device_uuid": self._device_uuid,
            "base_url": self._base_url,
        }

    @property
    def last_health(self) -> Mapping[str, object] | None:
        """Snapshot of the last ``health()``/``load()`` probe, or ``None``.

        ``describe`` never performs I/O, so Core reads this property after a
        startup health check to downgrade an unhealthy model.  Keys: ``status``,
        ``cuda_available``, ``cached``, ``revision``, ``max_duration``,
        ``model``, ``repo``, ``health_code``, ``models_code``, ``expired`` and
        ``qualified``.

        ``max_duration`` is the raw value *this* probe observed (``None`` when
        the response did not complete).  ``qualified`` is true only when that
        value was published, i.e. on a fully ``ok`` probe or a successful load.
        A degraded probe therefore reports its raw value with
        ``qualified=False`` even while the adapter still advertises an earlier
        qualified bound; read :attr:`qualified` and ``describe`` for the bound
        in force.
        """

        if self._last_health is None:
            return None
        return self._last_health.as_mapping()

    @property
    def qualified(self) -> bool:
        """True when the observed duration bound is verified and advertised.

        A fully ``ok`` authenticated probe or a successful ``POST
        /models/load`` publishes the observed bound and sets it; every load
        attempt clears it first, so a failed load never advertises the value it
        merely observed.  A failed or degraded probe leaves it (and the
        published value) untouched.  A failed generation does not clear it.
        When the probe reported no bound there is nothing to qualify, so the
        flag stays false.  No I/O is performed by this property.
        """

        return self._qualified

    def _effective_max_duration(self) -> float:
        maximum = min(_MAX_DURATION, self._service_max_duration)
        if self._qualified and self._observed_max_duration is not None:
            maximum = min(maximum, self._observed_max_duration)
        return max(_MIN_DURATION, maximum)

    def _effective_availability(self) -> str:
        if not self._enabled:
            return "disabled"
        if self._client is None:
            return "unhealthy"
        configured = self._settings.get("availability", "unqualified")
        if not isinstance(configured, str):
            configured = "unqualified"
        if configured == "ready":
            peak = self._settings.get("peak_vram_mib")
            if isinstance(peak, int) and not isinstance(peak, bool) and peak >= 1:
                return "ready"
            return "unqualified"
        if configured in ("disabled", "unhealthy", "unqualified"):
            return configured
        return "unqualified"

    def cold_start_ready(self) -> bool:
        """Prove the managed unit can be started on demand without any I/O.

        A configured/installed/ready model whose dedicated unit is currently
        stopped is a valid cold state.  This signal is local evidence only:
        the backend is enabled, has a dedicated unit and endpoint, readable
        credentials and a pinned model revision.  It never contacts the
        service, so it cannot start a unit or mask a genuinely degraded one
        (health still reports ``offline``/``degraded``).
        """

        if not self._enabled:
            return False
        if self._client is None or not self._base_url:
            return False
        if not self._unit:
            return False
        if self._protocol == _NATIVE_PROTOCOL:
            if not self._native_configuration_complete():
                return False
        elif self._model_revision is None:
            return False
        return self._read_token() is not None

    def _installation(self) -> str:
        configured = self._settings.get("installation", "unknown")
        if configured in ("missing", "installed", "unknown"):
            return str(configured)
        return "unknown"

    def _peak_vram_mib(self) -> int | None:
        peak = self._settings.get("peak_vram_mib")
        if isinstance(peak, int) and not isinstance(peak, bool) and peak >= 1:
            return peak
        return None

    def describe(self) -> tuple[Mapping[str, object], ...]:
        availability = self._effective_availability()
        input_schema = parameter_schema("StableAudioParameters")
        properties = input_schema.get("properties")
        if isinstance(properties, dict):
            duration = properties.get("duration")
            if isinstance(duration, dict):
                # Advertise the smallest known limit: the public cap, the
                # configured service limit and, only while qualified, the
                # observed service limit.  The observed value is recorded by a
                # probe but is published after a successful load (or a fully
                # ``ok`` authenticated probe); this method itself never
                # performs I/O.
                maximum = self._effective_max_duration()
                duration["maximum"] = maximum
                # The contract default (10 s) may exceed the service's observed
                # limit.  Keep the advertised default inside [minimum, maximum]
                # so REST and MCP never publish an unusable default.
                default = duration.get("default")
                minimum = duration.get("minimum", 0)
                if (
                    isinstance(default, (int, float))
                    and not isinstance(default, bool)
                ):
                    if isinstance(minimum, (int, float)) and default < minimum:
                        duration["default"] = minimum
                    elif default > maximum:
                        duration["default"] = maximum
        document = {
            "id": _MODEL_ID,
            "version": _MODEL_VERSION,
            "name": "Stable Audio 3 (managed)",
            "backend_id": self._backend_id,
            "modality": "audio",
            "installation": self._installation(),
            "availability": availability,
            "mock": False,
            "input_schema": input_schema,
            "resources": {
                "lane": "gpu",
                "peak_vram_mib": self._peak_vram_mib(),
                "timeout_seconds": self._timeout_seconds,
            },
            "output_formats": ["wav", "ogg"],
            "license_url": None,
        }
        return (deepcopy(document),)

    # -- credentials ----------------------------------------------------
    def _read_token(self) -> str | None:
        if self._token is not None:
            return self._token
        if not self._token_file:
            return None
        try:
            token = Path(self._token_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if not token or not token.isascii() or any(
            character.isspace() for character in token
        ):
            return None
        self._token = token
        return token

    def _auth_headers(self) -> dict[str, str] | None:
        token = self._read_token()
        if token is None:
            return None
        return {"Authorization": f"Bearer {token}"}

    def _require_client(self) -> httpx.AsyncClient:
        if not self._enabled:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service is disabled")
        if self._client is None:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service is not configured")
        return self._client

    def _require_headers(self) -> tuple[httpx.AsyncClient, dict[str, str]]:
        client = self._require_client()
        headers = self._auth_headers()
        if headers is None:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service is not configured")
        return client, headers

    @staticmethod
    def _require_model(plan: Plan) -> None:
        if plan.model_id != _MODEL_ID:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The requested model is not served")

    # -- health ---------------------------------------------------------
    def _request_timeout(self, deadline: float | None) -> float:
        """Per-request timeout: ``min(request_timeout_seconds, remaining)``.

        A positive readiness deadline shrinks every individual GET to the time
        left inside the window, so one slow response cannot outlive it.  The
        configured request timeout applies only when there is no deadline
        (``health`` probes without a readiness window).  A request that is
        still issued with no window left (or a sub-millisecond remainder) gets
        the smallest positive budget instead of the configured timeout, so it
        can never spend more than the readiness window; the probe also skips
        the catalogue GET entirely once the deadline has passed.
        """

        if deadline is None:
            return self._read_timeout
        remaining = deadline - asyncio.get_running_loop().time()
        return max(
            _MIN_REQUEST_TIMEOUT_SECONDS, min(self._read_timeout, remaining)
        )

    async def _get(
        self,
        client: httpx.AsyncClient,
        path: str,
        headers: Mapping[str, str],
        deadline: float | None,
    ) -> httpx.Response:
        """One GET bounded by the whole remaining readiness window.

        ``httpx`` applies its read timeout per read operation, so a server that
        sends headers immediately and then trickles the body can keep one
        exchange alive far beyond the configured timeout.  ``asyncio.timeout``
        bounds the complete exchange, including reading the full response body.
        The caller checks the deadline before issuing the request, so an
        expired window never starts a new one; the guard here is defence in
        depth.
        """

        timeout = self._request_timeout(deadline)
        if deadline is None:
            return await client.get(path, headers=headers, timeout=timeout)
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            return await client.get(path, headers=headers, timeout=timeout)

    def _read_health_document(
        self, document: Mapping[str, object] | None
    ) -> tuple[bool | None, float | None]:
        """Read the CUDA flag and ``service_max_duration`` from ``/health``.

        The observed limit is **probe-local**: it is returned to the caller and
        recorded in ``last_health`` so the raw value can be reported, but it is
        never written to the published bound here.  A degraded probe (a failed
        catalogue, CUDA/cache/revision mismatch, late answer) therefore cannot
        replace a bound that an earlier fully verified probe qualified.  Only
        :meth:`health` (fully ``ok``) and a successful :meth:`load` publish the
        value together with the qualification flag.
        """

        cuda: bool | None = None
        max_duration: float | None = None
        if document is None:
            return cuda, max_duration
        raw_cuda = document.get("cuda_available", document.get("cuda"))
        if isinstance(raw_cuda, bool):
            cuda = raw_cuda
        raw_duration = document.get("service_max_duration")
        if isinstance(raw_duration, (int, float)) and not isinstance(
            raw_duration, bool
        ):
            value = float(raw_duration)
            if value > 0:
                max_duration = value
        return cuda, max_duration

    async def _probe(self, *, deadline: float | None = None) -> _HealthSnapshot:
        """Read ``/health`` and ``/models`` and decide real readiness.

        ``deadline`` is the monotonic end of the readiness window.  One
        deadline bounds the complete exchange of each GET, including reading
        the full response body (:meth:`_get`).  A response that is still in
        flight at the deadline is cancelled, never accepted (``expired``), and
        no further GET is sent once the deadline has passed.  ``health`` passes
        no deadline, so a diagnostic probe is never bounded by a readiness
        window.

        The probe never raises (except cancellation).  A connection refusal
        before any response is the only ``transport_refusal`` (the sole
        retryable startup state).  A read timeout, protocol error, reset or a
        window expiry is a decision, not a startup wait.  ``/health``'s
        explicit non-200 answer is preserved and the catalogue is not
        requested; a catalogue failure after a ``200`` health is a
        reachable-but-degraded service.

        ``max_duration`` is the raw value this probe observed; the snapshot's
        ``qualified`` flag is false until :meth:`health` or :meth:`load`
        publishes it.
        """

        if not self._enabled:
            return _HealthSnapshot("offline")
        client = self._client
        if client is None:
            return _HealthSnapshot("offline")
        headers = self._auth_headers()
        if headers is None:
            return _HealthSnapshot("offline")

        loop = asyncio.get_running_loop()
        if deadline is not None and loop.time() >= deadline:
            # The window was consumed before the first request: issue nothing.
            return _HealthSnapshot("offline", expired=True)
        try:
            health_response = await self._get(client, "/health", headers, deadline)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return _HealthSnapshot("offline", transport_refusal=True)
        except TimeoutError:
            # The response (headers and/or body) did not finish inside the
            # window.  Nothing was observed and nothing is retried.
            return _HealthSnapshot("degraded", expired=True)
        except httpx.HTTPError:
            return _HealthSnapshot("offline")

        health_code = health_response.status_code
        health_document = _json_object(health_response) if health_code == 200 else None
        if self._protocol == _NATIVE_PROTOCOL:
            cuda: bool | None = None
            if health_document is not None:
                raw_cuda = health_document.get("cuda_available")
                if isinstance(raw_cuda, bool):
                    cuda = raw_cuda
            # Native bounds come only from the matched authenticated catalogue
            # entry, never from /health.
            max_duration: float | None = None
        else:
            cuda, max_duration = self._read_health_document(health_document)

        if health_code != 200:
            # An explicit answer (401/403, 4xx, 5xx): keep it, never ask the
            # catalogue and never reach load.
            status: Literal["ok", "degraded", "offline"] = (
                "offline" if health_code >= 500 else "degraded"
            )
            return _HealthSnapshot(
                status,
                health_code=health_code,
                cuda_available=cuda,
                max_duration=max_duration,
            )

        if deadline is not None and loop.time() >= deadline:
            # The health answer consumed the window: do not spend another
            # request and do not accept the probe.  The catalogue is only
            # requested while some window time is left.
            return _HealthSnapshot(
                "degraded",
                health_code=health_code,
                cuda_available=cuda,
                max_duration=max_duration,
                expired=True,
            )

        try:
            models_response = await self._get(client, "/models", headers, deadline)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # ``/health`` answered, so the service is reachable: a catalogue
            # failure is degraded, not a retryable startup refusal.
            return _HealthSnapshot(
                "degraded",
                health_code=health_code,
                cuda_available=cuda,
                max_duration=max_duration,
            )
        except TimeoutError:
            return _HealthSnapshot(
                "degraded",
                health_code=health_code,
                cuda_available=cuda,
                max_duration=max_duration,
                expired=True,
            )
        except httpx.HTTPError:
            return _HealthSnapshot(
                "degraded",
                health_code=health_code,
                cuda_available=cuda,
                max_duration=max_duration,
            )

        models_code = models_response.status_code
        models_document = _json_object(models_response) if models_code == 200 else None
        expired = deadline is not None and loop.time() >= deadline

        cached: bool | None = None
        revision: str | None = None
        matched_name: str | None = None
        matched_repo: str | None = None
        status = "ok"

        if self._protocol == _NATIVE_PROTOCOL:
            if health_document is None:
                status = "degraded"
            else:
                raw_status = health_document.get("status")
                if (
                    not isinstance(raw_status, str)
                    or raw_status.strip().lower() not in _HEALTHY_STATUSES
                ):
                    status = "degraded"
                if health_document.get("cuda_available") is not True:
                    # Stable Audio is a GPU-lane model: an absent or false CUDA
                    # flag cannot be treated as ready.
                    status = "degraded"
            if models_code != 200 or models_document is None:
                status = "degraded"
            else:
                if not self._native_configuration_complete():
                    status = "degraded"
                implementation = models_document.get("implementation_revision")
                if (
                    self._implementation_revision is None
                    or not isinstance(implementation, str)
                    or implementation != self._implementation_revision
                ):
                    status = "degraded"
                entries = models_document.get("models")
                if not isinstance(entries, list) or not entries:
                    status = "degraded"
                else:
                    matches: list[Mapping[str, object]] = []
                    for raw in entries:
                        if not isinstance(raw, Mapping):
                            continue
                        if raw.get("id") != self._model_name:
                            continue
                        if (
                            self._model_repo is None
                            or raw.get("repo") != self._model_repo
                        ):
                            continue
                        matches.append(raw)
                    if len(matches) != 1:
                        status = "degraded"
                    else:
                        entry = matches[0]
                        raw_cached = entry.get("cached")
                        if isinstance(raw_cached, bool):
                            cached = raw_cached
                        if cached is not True:
                            status = "degraded"
                        raw_revision = entry.get("revision")
                        if isinstance(raw_revision, str) and raw_revision:
                            revision = raw_revision
                        if (
                            self._model_revision is None
                            or revision != self._model_revision
                        ):
                            status = "degraded"
                        bound = _finite_number(entry.get("service_max_duration"))
                        if (
                            bound is None
                            or not (
                                _NATIVE_MIN_SERVICE_MAX_DURATION
                                <= bound
                                <= _NATIVE_MAX_SERVICE_MAX_DURATION
                            )
                        ):
                            status = "degraded"
                        else:
                            max_duration = bound
                        raw_name = entry.get("id")
                        if isinstance(raw_name, str) and raw_name:
                            matched_name = raw_name
                        raw_repo = entry.get("repo")
                        if isinstance(raw_repo, str) and raw_repo:
                            matched_repo = raw_repo
        elif models_code != 200 or models_document is None:
            status = "degraded"
        else:
            if health_document is not None:
                raw_status = health_document.get("status")
                if (
                    isinstance(raw_status, str)
                    and raw_status.strip().lower() not in _HEALTHY_STATUSES
                ):
                    status = "degraded"
            if cuda is not True:
                # Stable Audio is a GPU-lane model: an absent or false CUDA
                # flag cannot be treated as ready.
                status = "degraded"
            entries = models_document.get("models", models_document.get("items"))
            if not isinstance(entries, list) or not entries:
                status = "degraded"
            else:
                entry = _match_model_entry(entries, self._model_name, self._model_repo)
                if entry is None:
                    status = "degraded"
                else:
                    raw_cached = entry.get("cached")
                    if isinstance(raw_cached, bool):
                        cached = raw_cached
                    if cached is not True:
                        status = "degraded"
                    raw_revision = entry.get("revision")
                    if isinstance(raw_revision, str) and raw_revision:
                        revision = raw_revision
                    if (
                        self._model_revision is not None
                        and revision != self._model_revision
                    ):
                        status = "degraded"
                    raw_name = entry.get("name", entry.get("model", entry.get("id")))
                    if isinstance(raw_name, str) and raw_name:
                        matched_name = raw_name
                    raw_repo = entry.get("repo")
                    if isinstance(raw_repo, str) and raw_repo:
                        matched_repo = raw_repo

        if expired:
            # The catalogue answer arrived after the window: keep the observed
            # detail but never report a usable service.
            status = "degraded"

        return _HealthSnapshot(
            status,
            health_code=health_code,
            models_code=models_code,
            cuda_available=cuda,
            cached=cached,
            revision=revision or self._model_revision,
            max_duration=max_duration,
            model=matched_name or self._model_name,
            repo=matched_repo or self._model_repo,
            expired=expired,
        )

    def _publish_observed(self, max_duration: float | None) -> None:
        """Publish an observed bound and its qualification flag together.

        Only a fully ``ok`` probe or a successful ``POST /models/load`` calls
        this.  When the probe reported no bound there is nothing new to
        publish, so the previous value and flag stay untouched instead of
        advertising an unrelated stale value as verified.
        """

        if max_duration is None:
            return
        self._observed_max_duration = max_duration
        self._qualified = True

    async def health(self) -> LiteralHealth:
        snapshot = await self._probe()
        if snapshot.status == "ok":
            # A fully verified authenticated probe (health 200, catalogue 200,
            # CUDA, cached, pinned revision) publishes the observed bound.  A
            # failed/degraded probe publishes nothing: the previous qualified
            # value and flag stay untouched.  No load and no unit action.
            self._publish_observed(snapshot.max_duration)
            snapshot = replace(
                snapshot, qualified=snapshot.max_duration is not None
            )
        self._last_health = snapshot
        return snapshot.status

    # -- readiness ------------------------------------------------------
    def _readiness_window(self, plan: Plan) -> float:
        """Bound the readiness wait by the configured window and the deadline.

        ``plan.timeout_seconds`` is the claim deadline Runtime supervises; the
        safety margin keeps collection, publication and the terminal CAS inside
        it.  A zero result still performs exactly one probe (see
        :meth:`_probe_until_ready`), so a test or an expired claim fails closed
        instead of blocking.
        """

        deadline_budget = max(
            0.0, float(plan.timeout_seconds) - _READINESS_SAFETY_MARGIN_SECONDS
        )
        return max(0.0, min(self._readiness_seconds, deadline_budget))

    async def _probe_until_ready(
        self, plan: Plan
    ) -> tuple[_HealthSnapshot, float | None]:
        """Retry only a connection refusal, inside one monotonic deadline.

        ``systemctl start`` returning does not mean the HTTP listener is
        accepting connections yet.  Each iteration is the same authenticated
        ``GET /health`` + ``GET /models`` pair used by ``health``, bounded by a
        single monotonic deadline.  Only a connection refusal before any
        response is retried; a read timeout, a protocol error, an explicit
        answer (401/403, any non-200), a window expiry or a late response is a
        decision.  ``asyncio.sleep`` keeps the wait cancellable.

        The deadline is checked at the top of every iteration, immediately
        before the retry GET, so a sleep/backoff that reaches the deadline never
        sends another request.  The deadline is returned so the caller can also
        check it immediately before the load decision.

        Zero-window rule: ``readiness_seconds == 0`` (or a claim deadline with
        no room left after the safety margin) performs exactly one probe with
        the ordinary request timeout, never retries it, and never reaches
        ``POST /models/load`` unless that single probe is complete and ready.
        """

        loop = asyncio.get_running_loop()
        window = self._readiness_window(plan)
        # A zero window is the documented one-probe rule: no deadline rejection
        # (there is no wait to outlive), only one attempt.
        deadline = loop.time() + window if window > 0 else None
        snapshot: _HealthSnapshot | None = None
        while True:
            if deadline is not None and loop.time() >= deadline:
                # The window (including a sleep/backoff) elapsed: issue no
                # further request.  Keep the last refusal/decision detail.
                if snapshot is None:
                    snapshot = _HealthSnapshot("offline", expired=True)
                else:
                    snapshot = replace(snapshot, expired=True)
                self._last_health = snapshot
                return snapshot, deadline
            snapshot = await self._probe(deadline=deadline)
            self._last_health = snapshot
            if not snapshot.transport_refusal:
                return snapshot, deadline
            if deadline is None:
                return snapshot, deadline
            remaining = deadline - loop.time()
            if remaining <= 0:
                return snapshot, deadline
            await asyncio.sleep(min(_READINESS_POLL_SECONDS, remaining))

    # -- errors ---------------------------------------------------------
    @staticmethod
    def _map_status(status: int) -> RuntimeFault:
        if status == 409:
            return RuntimeFault("UPSTREAM_ERROR", "The audio service reported a conflict")
        if status == 429:
            return RuntimeFault("MODEL_UNAVAILABLE", "The audio service is busy")
        if status in (401, 403):
            return RuntimeFault(
                "UPSTREAM_ERROR", "The audio service rejected the credentials"
            )
        if status == 404:
            return RuntimeFault(
                "MODEL_UNAVAILABLE", "The audio service does not have the requested resource"
            )
        if status in (400, 422):
            # The adapter validates the public parameters itself, so a 400/422
            # from the upstream means the request shape was rejected by the
            # service (a contract problem), not that the caller's input was
            # invalid.  Keep the public code in the allowed upstream set.
            return RuntimeFault(
                "UPSTREAM_ERROR", "The audio service rejected the request"
            )
        if status >= 500:
            return RuntimeFault("UPSTREAM_ERROR", "The audio service failed")
        return RuntimeFault(
            "UPSTREAM_ERROR", "The audio service returned an unexpected response"
        )

    # -- lifecycle ------------------------------------------------------
    async def load(self, plan: Plan) -> None:
        """Qualify the service, wait for readiness, then load exactly once.

        The readiness probe is retried only for a transient connection refusal,
        bounded by one monotonic deadline (:meth:`_readiness_window`) and
        cancellable.  Missing or malformed credentials and an explicit 401/403
        fail immediately, and a reachable-but-degraded service is decided by the
        first complete probe rather than by retrying forever.

        ``protocol: extended`` sends exactly one ``POST /models/load`` after
        readiness.  ``protocol: native`` sends no load POST: the readiness and
        qualification proof is the entire load gate, and the unmodified service
        loads the model lazily inside the generation job.

        A load attempt starts unqualified: the observed duration bound is only
        advertised after a fully ``ok`` readiness/load confirmation, so a failed
        load keeps the configured/service bound.  The readiness deadline is
        checked again immediately before the load decision: a probe that became
        usable only as the window elapsed never sends the POST.

        The qualification belongs to the probe *this* load ran: the bound that
        probe observed is what gets published.  A diagnostic ``health()`` that
        completes while the extended ``POST /models/load`` is in flight owns
        ``last_health`` afterwards, so its own (possibly degraded) observation
        stays unqualified instead of being stamped with this load's flag.
        """

        self._require_model(plan)
        self._qualified = False
        client, headers = self._require_headers()
        snapshot, deadline = await self._probe_until_ready(plan)
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise RuntimeFault(
                "MODEL_UNAVAILABLE", "The audio service did not become ready in time"
            )
        if snapshot.health_code in (401, 403):
            # A reachable service rejected the credentials: retrying cannot help
            # and must not reach the load or generation endpoints.
            raise RuntimeFault(
                "MODEL_UNAVAILABLE", "The audio service rejected the credentials"
            )
        if snapshot.transport_refusal or snapshot.expired:
            # The listener never answered inside the readiness window (or
            # answered too late): the managed unit did not become usable, so no
            # load or generation may be attempted.
            raise RuntimeFault(
                "MODEL_UNAVAILABLE", "The audio service did not become ready in time"
            )
        if snapshot.health_code is not None and snapshot.health_code != 200:
            raise self._map_status(snapshot.health_code)
        if snapshot.status != "ok":
            # Empty catalogue, missing pins/repo/revision, uncached model,
            # missing CUDA, invalid bound or an unusable catalogue: fail before
            # asking the service to load or generate anything.
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service is not ready")
        if self._protocol == _NATIVE_PROTOCOL:
            # Native qualification is readiness-only; there is no
            # POST /models/load.  The probe's own bound is published together
            # with the qualification flag.
            self._publish_observed(snapshot.max_duration)
            if self._last_health is snapshot:
                self._last_health = replace(
                    snapshot, qualified=snapshot.max_duration is not None
                )
            if self._model_revision is not None:
                self._revisions[plan.fence] = self._model_revision
            return
        try:
            response = await client.post(
                "/models/load",
                json={"model": self._model_name, "mode": "text-to-audio"},
                headers=headers,
            )
        except httpx.HTTPError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service did not accept the load request"
            ) from None
        if response.status_code in (200, 201, 202, 204):
            # The successful load publishes the bound its own readiness probe
            # observed, with the flag.  The snapshot that probe produced is the
            # only one this load may qualify: a concurrent diagnostic probe can
            # have replaced ``_last_health`` while the POST was in flight, and
            # its raw value (for example a degraded 20 s) must stay
            # unqualified rather than inherit this load's flag.
            self._publish_observed(snapshot.max_duration)
            if self._last_health is snapshot:
                self._last_health = replace(
                    snapshot, qualified=snapshot.max_duration is not None
                )
            revision = self._revision_from_response(response)
            if revision is not None:
                self._revisions[plan.fence] = revision
            return
        raise self._map_status(response.status_code)

    @staticmethod
    def _revision_from_response(response: httpx.Response) -> str | None:
        try:
            document = response.json()
        except ValueError:
            return None
        return _revision_from_document(document)

    async def unload(self) -> None:
        if self._client is None:
            return
        headers = self._auth_headers()
        if headers is None:
            return
        try:
            response = await self._client.post("/models/unload", headers=headers)
        except httpx.HTTPError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service could not unload the model"
            ) from None
        if response.status_code in (200, 201, 202, 204, 409):
            return
        raise self._map_status(response.status_code)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- execution ------------------------------------------------------
    def _parameters(self, plan: Plan) -> _Parameters:
        raw = plan.parameters
        prompt = raw.get("prompt")
        if not isinstance(prompt, str):
            raise RuntimeFault("INVALID_INPUT", "prompt must be a non-empty string")
        if self._protocol == _NATIVE_PROTOCOL:
            # The pinned service's GenerateRequest uses
            # ``str_strip_whitespace=True``; send, correlate and record the
            # same normalized prompt.  Whitespace-only input is empty after
            # normalization and must fail before any generation POST.
            prompt = prompt.strip()
        if not prompt or len(prompt) > 2000:
            raise RuntimeFault("INVALID_INPUT", "prompt must be a non-empty string")

        duration_raw = raw.get("duration", 10)
        if isinstance(duration_raw, bool) or not isinstance(duration_raw, (int, float)):
            raise RuntimeFault("INVALID_INPUT", "duration must be a number")
        try:
            duration = float(duration_raw)
        except (OverflowError, ValueError):
            raise RuntimeFault("INVALID_INPUT", "duration must be a number") from None
        if duration < _MIN_DURATION:
            raise RuntimeFault("INVALID_INPUT", "duration must be at least 0.5 seconds")

        steps_raw = raw.get("steps", 8)
        if (
            isinstance(steps_raw, bool)
            or not isinstance(steps_raw, int)
            or not 1 <= steps_raw <= _MAX_STEPS
        ):
            raise RuntimeFault("INVALID_INPUT", "steps must be between 1 and 32")

        seed_raw = raw.get("seed")
        seed: int | None = None
        if seed_raw is not None:
            if (
                isinstance(seed_raw, bool)
                or not isinstance(seed_raw, int)
                or not 0 <= seed_raw <= 4294967295
            ):
                raise RuntimeFault(
                    "INVALID_INPUT", "seed must be an unsigned 32-bit integer"
                )
            seed = seed_raw

        ogg = raw.get("ogg", False)
        if not isinstance(ogg, bool):
            raise RuntimeFault("INVALID_INPUT", "ogg must be a boolean")

        duration = min(duration, self._effective_max_duration())

        return _Parameters(
            prompt=prompt,
            duration=duration,
            seed=seed,
            steps=steps_raw,
            ogg=ogg,
        )

    def _body(self, parameters: _Parameters) -> dict[str, object]:
        body: dict[str, object] = {
            "model": self._model_name,
            "mode": "text-to-audio",
            "prompt": parameters.prompt,
            "duration": parameters.duration,
            "steps": parameters.steps,
            "ogg": parameters.ogg,
        }
        if parameters.seed is not None:
            body["seed"] = parameters.seed
        return body

    async def run(self, plan: Plan, emit: Emit) -> Result:
        self._require_model(plan)
        client, headers = self._require_headers()
        if plan.fence in self._cancelled:
            raise _cancelled_fault()
        parameters = self._parameters(plan)
        payload = json.dumps(
            self._body(parameters), separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        if len(payload) > _MAX_REQUEST_BYTES:
            raise RuntimeFault("INVALID_INPUT", "The request is too large")
        request_headers = dict(headers)
        request_headers["Content-Type"] = "application/json"
        request_headers["Content-Length"] = str(len(payload))
        try:
            async with asyncio.timeout(plan.timeout_seconds):
                return await self._execute(
                    client, request_headers, payload, parameters, plan, emit
                )
        except TimeoutError:
            raise RuntimeFault(
                "TIMEOUT", "The audio service did not finish in time"
            ) from None

    async def _execute(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        payload: bytes,
        parameters: _Parameters,
        plan: Plan,
        emit: Emit,
    ) -> Result:
        try:
            response = await client.post(
                "/audio/generate", content=payload, headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        except httpx.TimeoutException:
            raise RuntimeFault(
                "UPSTREAM_UNKNOWN", "The audio service did not confirm the request"
            ) from None
        except httpx.TransportError:
            raise RuntimeFault(
                "UPSTREAM_UNKNOWN", "The audio service did not confirm the request"
            ) from None

        if response.status_code not in (200, 201, 202):
            raise self._map_status(response.status_code)

        # The POST headers carry Content-Type and Content-Length.  A body-less
        # GET must not reuse them: a real HTTP transport rejects the request
        # before sending it ("Too little data for declared Content-Length").
        query_headers = {
            name: value
            for name, value in headers.items()
            if name.lower() not in ("content-type", "content-length")
        }

        try:
            document = response.json()
        except ValueError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service returned an unexpected response"
            ) from None
        if not isinstance(document, Mapping):
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service returned an unexpected response"
            )
        job_id = document.get("job_id", document.get("id"))
        if not isinstance(job_id, str) or not job_id:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service returned an unexpected response"
            )
        self._jobs[plan.fence] = job_id
        revision = _revision_from_document(document)
        if revision is not None:
            self._revisions[plan.fence] = revision

        if plan.fence in self._cancelled:
            await self._cancel_upstream(client, query_headers, job_id)
            raise _cancelled_fault()

        await emit(Progress("RUNNING", "submitted", 0.0))
        job_document = await self._poll(
            client, query_headers, job_id, parameters, plan, emit
        )
        return await self._collect(
            client,
            query_headers,
            job_id,
            parameters,
            plan.staging,
            job_document,
            plan.fence,
        )

    def _native_stage_progress(
        self,
        document: Mapping[str, object],
        state: str,
        parameters: _Parameters,
    ) -> tuple[str, float | None]:
        """Map the native job lifecycle to sanitised Studio progress."""

        if state == "queued":
            return "submitted", 0.0
        stage = _safe_stage(document.get("stage"), state)
        if stage == "sampling":
            completed = document.get("completed_steps")
            if _is_int(completed):
                percent = round(
                    max(0.0, min(100.0, completed / parameters.steps * 100.0)), 1
                )
                return stage, percent
        return stage, None

    async def _poll(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
        parameters: _Parameters,
        plan: Plan,
        emit: Emit,
    ) -> Mapping[str, object]:
        last: tuple[str, float | None] | None = None
        while True:
            try:
                response = await client.get(
                    f"/jobs/{_quote(job_id)}", headers=headers
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise RuntimeFault(
                    "UPSTREAM_ERROR", "The audio service is unavailable"
                ) from None
            except httpx.TimeoutException:
                raise RuntimeFault("UPSTREAM_ERROR", "The audio service timed out") from None
            except httpx.TransportError:
                raise RuntimeFault(
                    "UPSTREAM_ERROR", "The audio service is unavailable"
                ) from None

            if response.status_code == 404:
                raise RuntimeFault("UPSTREAM_ERROR", "The audio service lost the job")
            if response.status_code != 200:
                raise self._map_status(response.status_code)
            try:
                document = response.json()
            except ValueError:
                raise RuntimeFault(
                    "UPSTREAM_ERROR", "The audio service returned an unexpected response"
                ) from None
            if not isinstance(document, Mapping):
                raise RuntimeFault(
                    "UPSTREAM_ERROR", "The audio service returned an unexpected response"
                )

            state = _state(document)
            if state in ("succeeded", "completed", "done"):
                return document
            if state in ("cancelled", "canceled"):
                raise _cancelled_fault()
            if state in ("failed", "error", "interrupted"):
                raise _terminal_fault(document, state)
            if self._protocol == _NATIVE_PROTOCOL:
                if state not in ("queued", "running", "cancelling"):
                    raise RuntimeFault(
                        "UPSTREAM_ERROR",
                        "The audio service returned an unknown job state",
                    )
                stage, percent = self._native_stage_progress(
                    document, state, parameters
                )
            else:
                if state not in _RUNNING_STATES:
                    raise RuntimeFault(
                        "UPSTREAM_ERROR",
                        "The audio service returned an unknown job state",
                    )
                stage = _safe_stage(document.get("stage"), state)
                percent = _percent(document, state)
            if (stage, percent) != last:
                await emit(Progress("RUNNING", stage, percent))
                last = (stage, percent)

            if plan.fence in self._cancelled:
                raise _cancelled_fault()
            await asyncio.sleep(self._poll_interval)

    async def _collect(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
        parameters: _Parameters,
        staging: Path,
        job_document: Mapping[str, object],
        fence: str,
    ) -> Result:
        if self._protocol == _NATIVE_PROTOCOL:
            return await self._collect_native(
                client,
                headers,
                job_id,
                parameters,
                staging,
                job_document,
            )
        metadata = await self._metadata(client, headers, job_id)
        wav_entry = metadata.entries.get("wav")
        wav_declared = (
            wav_entry.get("bytes") if isinstance(wav_entry, Mapping) else None
        )
        if not _is_int(wav_declared) or wav_declared <= 0:
            wav_declared = None
        wav_data = await self._download(
            client, headers, job_id, "wav", expected_bytes=wav_declared
        )
        wav_info = _validate_wav(wav_data)
        _validate_expected(metadata.entries.get("wav"), wav_data, format_name="wav")

        ogg_data: bytes | None = None
        if parameters.ogg:
            ogg_entry = metadata.entries.get("ogg")
            ogg_declared = (
                ogg_entry.get("bytes") if isinstance(ogg_entry, Mapping) else None
            )
            if not _is_int(ogg_declared) or ogg_declared <= 0:
                ogg_declared = None
            ogg_data = await self._download(
                client, headers, job_id, "ogg", expected_bytes=ogg_declared
            )
            _validate_ogg(ogg_data)
            _validate_expected(metadata.entries.get("ogg"), ogg_data, format_name="ogg")

        # Validate every artifact before writing any of them, so a broken OGG
        # never leaves a partially published WAV in staging.
        write_artifact(staging, "audio.wav", wav_data)
        if ogg_data is not None:
            write_artifact(staging, "audio.ogg", ogg_data)

        artifacts: list[ArtifactCandidate] = [
            _artifact_candidate(
                "audio.wav",
                wav_data,
                role="source",
                format_name="wav",
                parent_paths=(),
                extra=wav_info,
            )
        ]
        if ogg_data is not None:
            artifacts.append(
                _artifact_candidate(
                    "audio.ogg",
                    ogg_data,
                    role="derived",
                    format_name="ogg",
                    parent_paths=("audio.wav",),
                )
            )

        revision = (
            metadata.revision
            or _revision_from_document(job_document)
            or self._revisions.get(fence)
        )
        job_seed = job_document.get("seed")
        job_seed = (
            job_seed
            if isinstance(job_seed, int) and not isinstance(job_seed, bool)
            else None
        )
        if parameters.seed is not None:
            seed = parameters.seed
        elif metadata.seed is not None:
            seed = metadata.seed
        else:
            seed = job_seed
        effective: dict[str, object] = {
            "prompt": parameters.prompt,
            "duration": parameters.duration,
            "steps": parameters.steps,
            "ogg": parameters.ogg,
            "model": self._model_name,
        }
        if seed is not None:
            effective["seed"] = seed
        return Result(
            artifacts=tuple(artifacts),
            actual_model_revision=revision,
            seed=seed,
            effective_parameters=effective,
        )

    # -- native collection ----------------------------------------------
    def _validate_native_parameters(
        self,
        raw: object,
        parameters: _Parameters,
        *,
        expected_seed: int | None,
        message: str,
    ) -> int:
        def fail() -> RuntimeFault:
            return RuntimeFault("ARTIFACT_INVALID", message)

        if not isinstance(raw, Mapping):
            raise fail()
        model = raw.get("model")
        if not isinstance(model, str) or model != self._model_name:
            raise fail()
        mode = raw.get("mode")
        if not isinstance(mode, str) or mode != "text-to-audio":
            raise fail()
        prompt = raw.get("prompt")
        if not isinstance(prompt, str) or prompt != parameters.prompt:
            raise fail()
        duration = _finite_number(raw.get("duration"))
        if duration is None or duration != parameters.duration:
            raise fail()
        steps = raw.get("steps")
        if not _is_int(steps) or steps != parameters.steps:
            raise fail()
        ogg = raw.get("ogg")
        if not isinstance(ogg, bool) or ogg != parameters.ogg:
            raise fail()
        seed = raw.get("seed")
        if not _is_int(seed) or not 0 <= seed <= _NATIVE_SEED_MAX:
            raise fail()
        if expected_seed is not None and seed != expected_seed:
            raise fail()
        return seed

    def _validate_native_job_document(
        self,
        job_document: Mapping[str, object],
        job_id: str,
        parameters: _Parameters,
    ) -> int:
        message = "The generated audio does not match the request"
        document_job_id = job_document.get("job_id")
        if not isinstance(document_job_id, str) or document_job_id != job_id:
            raise RuntimeFault("ARTIFACT_INVALID", message)
        return self._validate_native_parameters(
            job_document.get("parameters"),
            parameters,
            expected_seed=parameters.seed,
            message=message,
        )

    def _validate_native_artifact(
        self,
        document: Mapping[str, object],
        job_id: str,
        parameters: _Parameters,
        resolved_seed: int,
    ) -> dict[str, Mapping[str, object]]:
        message = "The audio artifact metadata is invalid"

        def fail() -> RuntimeFault:
            return RuntimeFault("ARTIFACT_INVALID", message)

        if document.get("artifact_id") != job_id or not isinstance(
            document.get("artifact_id"), str
        ):
            raise fail()
        expected_identities = {
            "model": self._model_name,
            "model_repo": self._model_repo,
            "model_revision": self._model_revision,
            "implementation_revision": self._implementation_revision,
        }
        for key, expected in expected_identities.items():
            value = document.get(key)
            if not isinstance(value, str) or expected is None or value != expected:
                raise fail()
        self._validate_native_parameters(
            document.get("parameters"),
            parameters,
            expected_seed=resolved_seed,
            message=message,
        )
        duration = _finite_number(document.get("duration_seconds"))
        if duration is None or duration <= 0:
            raise fail()
        sample_rate = document.get("sample_rate")
        if not _is_int(sample_rate) or sample_rate <= 0:
            raise fail()
        channels = document.get("channels")
        if not _is_int(channels) or channels <= 0:
            raise fail()
        peak = _finite_number(document.get("peak_amplitude"))
        if peak is None or peak < 0:
            raise fail()
        for key in (
            "model_load_seconds",
            "model_load_peak_allocated_mib",
            "inference_seconds",
            "inference_peak_allocated_mib",
            "inference_peak_reserved_mib",
        ):
            metric = _finite_number(document.get(key))
            if metric is None or metric < 0:
                raise fail()

        raw_files = document.get("files")
        if not isinstance(raw_files, list):
            raise fail()
        entries: dict[str, Mapping[str, object]] = {}
        for item in raw_files:
            if not isinstance(item, Mapping):
                raise fail()
            format_name = item.get("format")
            if not isinstance(format_name, str) or format_name not in ("wav", "ogg"):
                raise fail()
            if format_name in entries:
                raise fail()
            if not isinstance(item.get("path"), str) or not isinstance(
                item.get("download_url"), str
            ):
                raise fail()
            size = item.get("bytes")
            if (
                not _is_int(size)
                or size <= 0
                or size > self._max_artifact_bytes
            ):
                raise fail()
            entries[format_name] = item
        expected_formats = ["wav"] + (["ogg"] if parameters.ogg else [])
        if len(entries) != len(expected_formats) or set(entries) != set(
            expected_formats
        ):
            raise fail()
        return entries

    def _validate_native_declared_bytes(
        self, entry: Mapping[str, object], data: bytes
    ) -> None:
        declared = entry.get("bytes")
        if (
            not _is_int(declared)
            or declared <= 0
            or declared > self._max_artifact_bytes
            or declared != len(data)
        ):
            raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact size is invalid")

    async def _native_metadata(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
    ) -> Mapping[str, object]:
        try:
            response = await client.get(
                f"/artifacts/{_quote(job_id)}/metadata", headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service is unavailable"
            ) from None
        except httpx.HTTPError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service is unavailable"
            ) from None
        if response.status_code == 404:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact metadata is missing"
            )
        if response.status_code != 200:
            raise self._map_status(response.status_code)
        try:
            document = response.json()
        except ValueError:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact metadata is invalid"
            ) from None
        if not isinstance(document, Mapping):
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact metadata is invalid"
            )
        return document

    async def _collect_native(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
        parameters: _Parameters,
        staging: Path,
        job_document: Mapping[str, object],
    ) -> Result:
        resolved_seed = self._validate_native_job_document(
            job_document, job_id, parameters
        )
        metadata = await self._native_metadata(client, headers, job_id)
        entries = self._validate_native_artifact(
            metadata, job_id, parameters, resolved_seed
        )

        wav_declared = entries["wav"].get("bytes")
        wav_data = await self._download(
            client, headers, job_id, "wav", expected_bytes=wav_declared
        )
        wav_info = _validate_wav(wav_data)
        self._validate_native_declared_bytes(entries["wav"], wav_data)

        ogg_data: bytes | None = None
        if parameters.ogg:
            ogg_declared = entries["ogg"].get("bytes")
            ogg_data = await self._download(
                client, headers, job_id, "ogg", expected_bytes=ogg_declared
            )
            _validate_ogg(ogg_data)
            self._validate_native_declared_bytes(entries["ogg"], ogg_data)

        # Validate every artifact before writing any of them, so a broken OGG
        # never leaves a partially published WAV in staging.
        write_artifact(staging, "audio.wav", wav_data)
        if ogg_data is not None:
            write_artifact(staging, "audio.ogg", ogg_data)

        provenance: dict[str, object] = {
            "digest_source": "local_sha256",
            "upstream_sha256_verified": False,
        }
        artifacts: list[ArtifactCandidate] = [
            _artifact_candidate(
                "audio.wav",
                wav_data,
                role="source",
                format_name="wav",
                parent_paths=(),
                extra={**wav_info, **provenance},
            )
        ]
        if ogg_data is not None:
            artifacts.append(
                _artifact_candidate(
                    "audio.ogg",
                    ogg_data,
                    role="derived",
                    format_name="ogg",
                    parent_paths=("audio.wav",),
                    extra=provenance,
                )
            )

        revision = metadata.get("model_revision")
        effective: dict[str, object] = {
            "prompt": parameters.prompt,
            "duration": parameters.duration,
            "steps": parameters.steps,
            "ogg": parameters.ogg,
            "model": self._model_name,
            "mode": "text-to-audio",
            "seed": resolved_seed,
        }
        return Result(
            artifacts=tuple(artifacts),
            actual_model_revision=revision if isinstance(revision, str) else None,
            seed=resolved_seed,
            effective_parameters=effective,
        )

    async def _metadata(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
    ) -> _ArtifactMetadata:
        try:
            response = await client.get(
                f"/artifacts/{_quote(job_id)}/metadata", headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        except httpx.HTTPError:
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        if response.status_code == 404:
            raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact metadata is missing")
        if response.status_code != 200:
            raise self._map_status(response.status_code)
        try:
            document = response.json()
        except ValueError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service returned an unexpected response"
            ) from None
        if not isinstance(document, Mapping):
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service returned an unexpected response"
            )

        entries: dict[str, Mapping[str, object]] = {}
        items = document.get("artifacts")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                format_name = item.get("format")
                if isinstance(format_name, str):
                    entries[format_name.lower()] = dict(item)
        for format_name in ("wav", "ogg"):
            value = document.get(format_name)
            if isinstance(value, Mapping) and format_name not in entries:
                entry = dict(value)
                entry.setdefault("format", format_name)
                entries[format_name] = entry

        seed_value = document.get("seed")
        seed = (
            seed_value
            if isinstance(seed_value, int) and not isinstance(seed_value, bool)
            else None
        )
        return _ArtifactMetadata(
            entries=entries,
            seed=seed,
            revision=_revision_from_document(document),
        )

    async def _download(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
        format_name: str,
        *,
        expected_bytes: int | None = None,
    ) -> bytes:
        """Download one artifact with a hard streaming byte bound.

        Both protocols use the same bounded path.  The configured
        ``max_artifact_bytes`` cap and (when supplied) the declared metadata
        byte count are enforced *while reading*: a contradictory
        ``Content-Length``, a compressed response, an unknown-length body that
        crosses the bound, a truncated/mismatched body or a transport failure
        ends the exchange immediately and closes the response.  No response
        body is buffered beyond the configured bound, and nothing is written
        to staging here; callers validate every artifact before writing.
        """

        if expected_bytes is not None:
            if not _is_int(expected_bytes) or expected_bytes <= 0:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact size is invalid"
                )
            if expected_bytes > self._max_artifact_bytes:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is invalid"
                )
            limit = min(self._max_artifact_bytes, expected_bytes)
        else:
            limit = self._max_artifact_bytes

        def size_invalid() -> RuntimeFault:
            return RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact size is invalid"
            )

        try:
            async with client.stream(
                "GET",
                f"/artifacts/{_quote(job_id)}",
                params={"format": format_name},
                headers=headers,
            ) as response:
                if response.status_code == 404:
                    raise RuntimeFault(
                        "ARTIFACT_INVALID", "The audio artifact is missing"
                    )
                if response.status_code != 200:
                    raise self._map_status(response.status_code)

                # Never decode an encoded artifact: a compressed body would
                # bypass the byte bound and permit unbounded expansion.
                for header in response.headers.get_list("content-encoding"):
                    tokens = [
                        token.strip().lower()
                        for token in header.split(",")
                        if token.strip()
                    ]
                    if any(token not in ("identity",) for token in tokens):
                        raise RuntimeFault(
                            "ARTIFACT_INVALID",
                            "The audio artifact encoding is invalid",
                        )
                for header in response.headers.get_list("transfer-encoding"):
                    tokens = [
                        token.strip().lower()
                        for token in header.split(",")
                        if token.strip()
                    ]
                    if any(token not in ("chunked", "identity") for token in tokens):
                        raise RuntimeFault(
                            "ARTIFACT_INVALID",
                            "The audio artifact encoding is invalid",
                        )

                declared_type = response.headers.get("content-type")
                if declared_type is not None and not _media_type_matches(
                    declared_type, format_name
                ):
                    raise RuntimeFault(
                        "ARTIFACT_INVALID",
                        "The audio artifact media type is invalid",
                    )

                declared_length: int | None = None
                lengths = response.headers.get_list("content-length")
                if lengths:
                    if len(lengths) != 1:
                        raise size_invalid()
                    raw_length = lengths[0].strip()
                    if not raw_length.isascii() or not raw_length.isdigit():
                        raise size_invalid()
                    try:
                        declared_length = int(raw_length)
                    except (OverflowError, ValueError):
                        raise size_invalid() from None
                    if (
                        declared_length <= 0
                        or declared_length > self._max_artifact_bytes
                        or declared_length > limit
                        or (
                            expected_bytes is not None
                            and declared_length != expected_bytes
                        )
                    ):
                        raise size_invalid()
                    # A body longer than its declared Content-Length is also an
                    # over-limit response: stop reading at that boundary too.
                    limit = min(limit, declared_length)

                chunks = bytearray()
                received = 0
                chunk_size = min(64 * 1024, max(1, limit // 8))
                try:
                    # ``aiter_bytes`` works for both a live network stream and
                    # a pre-read MockTransport response; encoded bodies were
                    # rejected above, so no bounded decoder expansion occurs.
                    async for chunk in response.aiter_bytes(chunk_size=chunk_size):
                        if not chunk:
                            continue
                        received += len(chunk)
                        if received > limit:
                            raise size_invalid()
                        chunks.extend(chunk)
                except RuntimeFault:
                    raise
                except httpx.HTTPError:
                    raise RuntimeFault(
                        "UPSTREAM_ERROR", "The audio service is unavailable"
                    ) from None
                if declared_length is not None and received != declared_length:
                    raise size_invalid()
                if expected_bytes is not None and received != expected_bytes:
                    raise size_invalid()
                if received <= 0:
                    raise RuntimeFault(
                        "ARTIFACT_INVALID", "The audio artifact is invalid"
                    )
                return bytes(chunks)
        except RuntimeFault:
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service is unavailable"
            ) from None
        except httpx.HTTPError:
            raise RuntimeFault(
                "UPSTREAM_ERROR", "The audio service is unavailable"
            ) from None

    # -- cancellation ---------------------------------------------------
    async def cancel(self, fence: str) -> None:
        self._cancelled.add(fence)
        job_id = self._jobs.get(fence)
        if job_id is None or self._client is None:
            return
        headers = self._auth_headers()
        if headers is None:
            return
        await self._cancel_upstream(self._client, headers, job_id)

    async def _cancel_upstream(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
    ) -> None:
        try:
            await client.post(f"/jobs/{_quote(job_id)}/cancel", headers=headers)
        except httpx.HTTPError:
            raise _unverified_fault() from None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._cancel_confirm_seconds
        while loop.time() < deadline:
            try:
                response = await client.get(f"/jobs/{_quote(job_id)}", headers=headers)
            except httpx.HTTPError:
                raise _unverified_fault() from None
            if response.status_code == 404:
                if self._protocol == _NATIVE_PROTOCOL:
                    # Native requires a terminal job status; a lost job is not
                    # proof of cancellation.
                    raise _unverified_fault()
                return
            if response.status_code == 200:
                try:
                    document = response.json()
                except ValueError:
                    document = None
                if isinstance(document, Mapping):
                    state = _state(document)
                    if state in _TERMINAL_STATES:
                        return
            await asyncio.sleep(self._poll_interval)
        raise _unverified_fault()


def _revision_from_document(document: object) -> str | None:
    if not isinstance(document, Mapping):
        return None
    for key in ("revision", "model_revision"):
        value = document.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _percent(document: Mapping[str, object], state: str) -> float | None:
    completed = document.get("completed_steps")
    total = document.get("total_steps")
    if (
        isinstance(completed, int)
        and not isinstance(completed, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total > 0
    ):
        return round(max(0.0, min(100.0, completed / total * 100.0)), 1)
    if state in ("queued", "pending"):
        return 0.0
    return None


def _terminal_fault(document: Mapping[str, object], state: str) -> RuntimeFault:
    code = ""
    error = document.get("error")
    if isinstance(error, Mapping):
        raw = error.get("code")
        if isinstance(raw, str):
            code = raw.strip().lower()
    if code in ("cancelled", "canceled"):
        return _cancelled_fault()
    if state == "interrupted" or code == "interrupted":
        # docs/BACKEND_SPEC.md asks for error.code=interrupted, but the public
        # ErrorCode enum has no such value.  The contract is authoritative, so
        # the distinction is carried in the sanitised message instead of
        # emitting an invalid code.
        return RuntimeFault("UPSTREAM_ERROR", "The upstream job was interrupted")
    return RuntimeFault("UPSTREAM_ERROR", "The audio service reported a failed job")


def _validate_expected(
    entry: Mapping[str, object] | None, data: bytes, *, format_name: str
) -> None:
    """Cross-check the declared artifact metadata against the actual bytes."""

    if not isinstance(entry, Mapping):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact metadata is missing")

    declared_format = entry.get("format")
    if (
        not isinstance(declared_format, str)
        or declared_format.strip().lower() != format_name
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact format is invalid")

    expected_bytes = entry.get("bytes")
    if (
        isinstance(expected_bytes, bool)
        or not isinstance(expected_bytes, int)
        or expected_bytes != len(data)
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact size is invalid")

    expected_sha = entry.get("sha256")
    if (
        not isinstance(expected_sha, str)
        or expected_sha.strip().lower() != hashlib.sha256(data).hexdigest()
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact digest is invalid")

    declared_type = entry.get(
        "media_type", entry.get("content_type", entry.get("mime_type"))
    )
    if declared_type is not None and not _media_type_matches(declared_type, format_name):
        raise RuntimeFault(
            "ARTIFACT_INVALID", "The audio artifact media type is invalid"
        )


def _validate_wav(data: bytes) -> dict[str, object]:
    """Validate a canonical PCM16 RIFF/WAVE file, including the data chunk.

    The data chunk must be the final chunk and its declared size must equal the
    bytes actually present.  This rejects truncated downloads that the ``wave``
    module alone would accept.
    """

    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")
    riff_size = struct.unpack_from("<I", data, 4)[0]
    if riff_size + 8 != len(data):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")

    fmt: tuple[int, int, int, int, int, int] | None = None
    data_chunk: tuple[int, int] | None = None
    position = 12
    while position + 8 <= len(data):
        chunk_id = data[position : position + 4]
        chunk_size = struct.unpack_from("<I", data, position + 4)[0]
        body_start = position + 8
        body_end = body_start + chunk_size
        if body_end > len(data):
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not a WAV file"
            )
        if chunk_id == b"fmt ":
            if fmt is not None or chunk_size < 16:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not a WAV file"
                )
            fmt = struct.unpack_from("<HHIIHH", data, body_start)
        elif chunk_id == b"data":
            if data_chunk is not None:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not a WAV file"
                )
            data_chunk = (body_start, chunk_size)
        position = body_end + (chunk_size & 1)

    if position != len(data) or fmt is None or data_chunk is None:
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")

    audio_format, channels, rate, byte_rate, block_align, width = fmt
    data_start, data_size = data_chunk
    if (
        audio_format != 1
        or width != 16
        or channels not in (1, 2)
        or rate < 8000
        or block_align != channels * 2
        or byte_rate != rate * block_align
        or data_size <= 0
        or data_size % block_align != 0
        or data_start + data_size != len(data)
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")

    frames = data_size // block_align
    return {
        "sample_rate": rate,
        "channels": channels,
        "sample_width": 2,
        "frames": frames,
        "duration_seconds": frames / rate,
    }


def _ogg_crc_table() -> tuple[int, ...]:
    table: list[int] = []
    for index in range(256):
        value = index << 24
        for _ in range(8):
            if value & 0x80000000:
                value = ((value << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                value = (value << 1) & 0xFFFFFFFF
        table.append(value)
    return tuple(table)


_OGG_CRC_TABLE = _ogg_crc_table()


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC_TABLE[((crc >> 24) & 0xFF) ^ byte]
    return crc


def _validate_ogg(data: bytes) -> None:
    """Validate real Ogg pages: capture pattern, CRC, BOS/EOS and sequencing.

    A 27-byte header stub has no EOS page and therefore fails.  The parser also
    rejects truncated pages, bad CRCs, duplicate BOS pages and sequence gaps.
    """

    if len(data) < 27 or data[:4] != _OGG_CAPTURE:
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not an OGG file")

    position = 0
    serial: int | None = None
    expected_sequence = 0
    pages = 0
    saw_bos = False
    saw_eos = False
    total_body = 0

    while position < len(data):
        if len(data) - position < 27:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )
        if data[position : position + 4] != _OGG_CAPTURE or data[position + 4] != 0:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )
        header_type = data[position + 5]
        if header_type & _OGG_RESERVED:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )
        page_serial = struct.unpack_from("<I", data, position + 14)[0]
        page_sequence = struct.unpack_from("<I", data, position + 18)[0]
        stored_crc = struct.unpack_from("<I", data, position + 22)[0]
        segments = data[position + 26]
        segment_end = position + 27 + segments
        if segment_end > len(data):
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )
        body_length = sum(data[position + 27 : segment_end])
        body_end = segment_end + body_length
        if body_end > len(data):
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )

        page = bytearray(data[position:body_end])
        page[22:26] = b"\x00\x00\x00\x00"
        if _ogg_crc(bytes(page)) != stored_crc:
            raise RuntimeFault(
                "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
            )

        if pages == 0:
            if (header_type & _OGG_BOS) == 0 or (header_type & _OGG_CONTINUED):
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )
            if body_length == 0:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )
            serial = page_serial
            saw_bos = True
            if page_sequence != 0:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )
        else:
            if header_type & _OGG_BOS or page_serial != serial:
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )
            if page_sequence != ((expected_sequence + 1) & 0xFFFFFFFF):
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )

        if header_type & _OGG_EOS:
            if saw_eos or body_end != len(data):
                raise RuntimeFault(
                    "ARTIFACT_INVALID", "The audio artifact is not an OGG file"
                )
            saw_eos = True

        expected_sequence = page_sequence
        total_body += body_length
        pages += 1
        position = body_end

    if position != len(data) or pages < 2 or not saw_bos or not saw_eos or not total_body:
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not an OGG file")


def _artifact_candidate(
    relative_path: str,
    data: bytes,
    *,
    role: Literal["source", "derived", "preview"],
    format_name: str,
    parent_paths: tuple[str, ...],
    extra: Mapping[str, object] | None = None,
) -> ArtifactCandidate:
    metadata: dict[str, object] = {
        "sha256": artifact_sha256(data),
        "bytes": len(data),
    }
    if extra:
        metadata.update(extra)
    return ArtifactCandidate(
        relative_path=relative_path,
        role=role,
        format=format_name,
        media_type=media_type_for_format(format_name),
        preview_kind=None,
        parent_paths=parent_paths,
        metadata=metadata,
    )
