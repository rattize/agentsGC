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
import io
import json
import wave
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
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

__all__ = ["StableAudioAdapter"]

_MODEL_ID = "stable-audio"
_MODEL_VERSION = "1"
_DEFAULT_MODEL = "medium"
_MAX_DURATION = 30.0
_MIN_DURATION = 0.5
_MAX_STEPS = 32
_MAX_REQUEST_BYTES = 16 * 1024
_DEFAULT_MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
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
_RUNNING_STATES = frozenset({"queued", "pending", "running", "processing"})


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


class StableAudioAdapter:
    """Adapter for the operator-provisioned Stable Audio HTTP service."""

    def __init__(
        self,
        backend_id: str,
        settings: Mapping[str, object],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._backend_id = backend_id
        self._settings = dict(settings)
        self._enabled = bool(settings.get("enabled", False))
        self._model_name = str(settings.get("model", _DEFAULT_MODEL))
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
        self._observed_max_duration: float | None = None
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
        document = {
            "id": _MODEL_ID,
            "version": _MODEL_VERSION,
            "name": "Stable Audio 3 (managed)",
            "backend_id": self._backend_id,
            "modality": "audio",
            "installation": self._installation(),
            "availability": availability,
            "mock": False,
            "input_schema": parameter_schema("StableAudioParameters"),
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
    async def health(self) -> LiteralHealth:
        try:
            if self._client is None:
                return "offline"
            headers = self._auth_headers()
            if headers is None:
                return "offline"
            health_response = await self._client.get("/health", headers=headers)
            models_response = await self._client.get("/models", headers=headers)
        except Exception:
            return "offline"
        if health_response.status_code != 200:
            return "degraded" if health_response.status_code < 500 else "offline"
        if models_response.status_code != 200:
            return "degraded"
        try:
            health_document = health_response.json()
            models_document = models_response.json()
        except ValueError:
            return "degraded"
        if not isinstance(health_document, Mapping) or not isinstance(
            models_document, Mapping
        ):
            return "degraded"
        status = health_document.get("status")
        if isinstance(status, str) and status.lower() not in ("ok", "healthy", "ready"):
            return "degraded"
        cuda = health_document.get("cuda_available", health_document.get("cuda"))
        if cuda is False:
            return "degraded"
        if not isinstance(models_document.get("models"), list) and not isinstance(
            models_document.get("items"), list
        ):
            return "degraded"
        return "ok"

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
            return RuntimeFault("INVALID_INPUT", "The audio service rejected the request")
        if status >= 500:
            return RuntimeFault("UPSTREAM_ERROR", "The audio service failed")
        return RuntimeFault(
            "UPSTREAM_ERROR", "The audio service returned an unexpected response"
        )

    # -- lifecycle ------------------------------------------------------
    async def load(self, plan: Plan) -> None:
        self._require_model(plan)
        client, headers = self._require_headers()
        try:
            health_response = await client.get("/health", headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        except httpx.HTTPError:
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        if health_response.status_code != 200:
            raise self._map_status(health_response.status_code)
        self._observe_health(health_response)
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
            revision = self._revision_from_response(response)
            if revision is not None:
                self._revisions[plan.fence] = revision
            return
        raise self._map_status(response.status_code)

    def _observe_health(self, response: httpx.Response) -> None:
        try:
            document = response.json()
        except ValueError:
            return
        if not isinstance(document, Mapping):
            return
        status = document.get("status")
        if isinstance(status, str) and status.lower() not in ("ok", "healthy", "ready"):
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service is not ready")
        cuda = document.get("cuda_available", document.get("cuda"))
        if cuda is False:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The audio service has no CUDA device")
        duration = document.get("service_max_duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            value = float(duration)
            if value > 0:
                self._observed_max_duration = value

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
        if not isinstance(prompt, str) or not prompt or len(prompt) > 2000:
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

        maximum = min(_MAX_DURATION, self._service_max_duration)
        if self._observed_max_duration is not None:
            maximum = min(maximum, self._observed_max_duration)
        maximum = max(_MIN_DURATION, maximum)
        duration = min(duration, maximum)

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
            await self._cancel_upstream(client, headers, job_id)
            raise _cancelled_fault()

        await emit(Progress("RUNNING", "submitted", 0.0))
        job_document = await self._poll(client, headers, job_id, plan, emit)
        return await self._collect(
            client, headers, job_id, parameters, plan.staging, job_document, plan.fence
        )

    async def _poll(
        self,
        client: httpx.AsyncClient,
        headers: Mapping[str, str],
        job_id: str,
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
            if state not in _RUNNING_STATES:
                raise RuntimeFault(
                    "UPSTREAM_ERROR", "The audio service returned an unknown job state"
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
        metadata = await self._metadata(client, headers, job_id)
        wav_data = await self._download(client, headers, job_id, "wav")
        wav_info = _validate_wav(wav_data)
        _validate_expected(metadata.entries.get("wav"), wav_data)

        ogg_data: bytes | None = None
        if parameters.ogg:
            ogg_data = await self._download(client, headers, job_id, "ogg")
            _validate_ogg(ogg_data)
            _validate_expected(metadata.entries.get("ogg"), ogg_data)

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
                entries[format_name] = dict(value)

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
    ) -> bytes:
        try:
            response = await client.get(
                f"/artifacts/{_quote(job_id)}",
                params={"format": format_name},
                headers=headers,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        except httpx.HTTPError:
            raise RuntimeFault("UPSTREAM_ERROR", "The audio service is unavailable") from None
        if response.status_code == 404:
            raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is missing")
        if response.status_code != 200:
            raise self._map_status(response.status_code)
        data = response.content
        if not data or len(data) > self._max_artifact_bytes:
            raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is invalid")
        return data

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
    entry: Mapping[str, object] | None, data: bytes
) -> None:
    if entry is None:
        return
    expected_bytes = entry.get("bytes")
    if (
        isinstance(expected_bytes, int)
        and not isinstance(expected_bytes, bool)
        and expected_bytes != len(data)
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact size is invalid")
    expected_sha = entry.get("sha256")
    if isinstance(expected_sha, str) and expected_sha:
        if expected_sha.strip().lower() != hashlib.sha256(data).hexdigest():
            raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact digest is invalid")


def _validate_wav(data: bytes) -> dict[str, object]:
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")
    try:
        with wave.open(io.BytesIO(data), "rb") as handle:
            channels = handle.getnchannels()
            rate = handle.getframerate()
            width = handle.getsampwidth()
            frames = handle.getnframes()
            compression = handle.getcomptype()
    except (wave.Error, EOFError, ValueError):
        raise RuntimeFault(
            "ARTIFACT_INVALID", "The audio artifact is not a WAV file"
        ) from None
    if (
        channels not in (1, 2)
        or width != 2
        or rate < 8000
        or frames <= 0
        or compression != "NONE"
    ):
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not a WAV file")
    return {
        "sample_rate": rate,
        "channels": channels,
        "sample_width": width,
        "frames": frames,
        "duration_seconds": frames / rate if rate else 0.0,
    }


def _validate_ogg(data: bytes) -> None:
    if len(data) < 27 or data[:4] != b"OggS" or data[4] != 0:
        raise RuntimeFault("ARTIFACT_INVALID", "The audio artifact is not an OGG file")
    segments = data[26]
    if len(data) < 27 + segments:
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
