"""A16-D02: native Stable Sound protocol adapter regressions.

All tests use ``httpx.MockTransport`` and embedded audio bytes only: no
sockets, CUDA, systemd units, network or model weights.  The native fixture
matches the pinned service source revision ``90d1df2`` (OpenAPI ``0.1.0``,
implementation revision ``4007b6…``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from openapi_spec_validator import validate as validate_openapi

from studio.backends.media import seed_digest, synth_samples, wav_bytes
from studio.backends.stable_audio import StableAudioAdapter
from studio.contracts.runtime import Progress, RuntimeFault
from tests.backends.audio_fixtures import ogg_vorbis_fixture
from tests.backends.conftest import parse_ogg, parse_wav, run_plan
from tests.backends.test_stable_audio_http import stable_plan

REPO_ROOT = Path(__file__).resolve().parents[2]
NATIVE_TOKEN = "fixture-native-audio-token-00000000000001"
MODEL = "medium"
MODEL_REPO = "stabilityai/stable-audio-3-medium"
MODEL_REVISION = "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
IMPLEMENTATION_REVISION = "4007b6f2987bcb760626c2b4ae3e3541753984e9"
JOB_ID = "11111111-1111-4111-8111-111111111111"
OPENAPI_COMPACT_SHA256 = (
    "4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db"
)


def _wav_fixture() -> bytes:
    return wav_bytes(synth_samples(seed_digest("native-audio-fixture", 1)))


def _json_response(status: int, payload: object) -> httpx.Response:
    """Encode a fixture response, including explicitly injected NaN/Infinity."""

    return httpx.Response(
        status,
        content=json.dumps(payload, allow_nan=True).encode("utf-8"),
        headers={"content-type": "application/json"},
    )


def _model_entry(**overrides: object) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": MODEL,
        "repo": MODEL_REPO,
        "revision": MODEL_REVISION,
        "use": "music, SFX, ambience",
        "official_max_duration": 380,
        "service_max_duration": 3,
        "cached": True,
        "loaded": False,
    }
    entry.update(overrides)
    return entry


class NativeUpstream:
    """Stateful fake of the unmodified native Stable Sound HTTP contract."""

    def __init__(self, token: str = NATIVE_TOKEN) -> None:
        self.token = token
        self.requests: list[httpx.Request] = []
        self.generate_requests: list[httpx.Request] = []
        self.load_requests: list[httpx.Request] = []
        self.health_status = 200
        self.health_cuda: object = True
        self.health_status_value: object = "ok"
        self.health_raw: bytes | None = None
        self.health_error: Exception | None = None
        self.models_status = 200
        self.models_implementation_revision: object = IMPLEMENTATION_REVISION
        self.models: list[dict[str, Any]] = [_model_entry()]
        self.models_raw: bytes | None = None
        self.models_error: Exception | None = None
        self.generate_status = 202
        self.generate_error: Exception | None = None
        self.generate_raw: bytes | None = None
        self.job_id = JOB_ID
        self.job_status_override: int = 200
        self.job_raw: bytes | None = None
        self.job_error: Exception | None = None
        self.job_script: list[dict[str, Any]] = [
            {"status": "queued", "stage": "queued", "completed_steps": 0},
            {"status": "running", "stage": "loading", "completed_steps": 0},
            {"status": "running", "stage": "sampling", "completed_steps": 2},
            {"status": "running", "stage": "sampling", "completed_steps": 8},
            {"status": "running", "stage": "saving", "completed_steps": 8},
            {"status": "succeeded", "stage": "complete", "completed_steps": 8},
        ]
        self.job_index = 0
        self.job_id_override: object | None = None
        self.job_parameters_override: object | None = None
        self.metadata_status = 200
        self.metadata_error: Exception | None = None
        self.metadata_raw: bytes | None = None
        self.metadata_override: dict[str, Any] | None = None
        self.download_error: Exception | None = None
        self.wav = _wav_fixture()
        self.ogg = ogg_vorbis_fixture()
        self.wav_override: bytes | None = None
        self.ogg_override: bytes | None = None
        self.wav_content_type: str | None = "audio/wav"
        self.ogg_content_type: str | None = "audio/ogg"
        self.metadata_path = "/etc/passwd"
        self.download_url = "http://evil.invalid/secret.wav"
        self.resolved_seed = 4242
        self.last_job_parameters: dict[str, Any] | None = None
        self.cancel_status = 200
        self.cancel_mode = "confirm"
        self.cancel_requested = False
        self.cancel_polls = 0
        self.unload_status = 200
        # /health deliberately has an extra field: native ignores it.
        self.health_extra_service_max_duration = 99
        self.artifact_mutator = None
        self.job_document_mutator = None

    # -- helpers ---------------------------------------------------------
    def _auth_ok(self, request: httpx.Request) -> bool:
        return request.headers.get("authorization") == f"Bearer {self.token}"

    def artifact_document(self) -> dict[str, Any]:
        parameters = dict(self.last_job_parameters or self._default_parameters())
        files = [
            {
                "format": "wav",
                "path": self.metadata_path,
                "download_url": self.download_url,
                "bytes": len(self.wav),
            }
        ]
        if parameters.get("ogg"):
            files.append(
                {
                    "format": "ogg",
                    "path": self.metadata_path,
                    "download_url": self.download_url,
                    "bytes": len(self.ogg),
                }
            )
        document = {
            "artifact_id": self.job_id,
            "model": MODEL,
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
            "implementation_revision": IMPLEMENTATION_REVISION,
            "parameters": parameters,
            "duration_seconds": 0.5,
            "sample_rate": 8000,
            "channels": 1,
            "peak_amplitude": 0.5,
            "model_load_seconds": 0.1,
            "model_load_peak_allocated_mib": 100.0,
            "inference_seconds": 0.2,
            "inference_peak_allocated_mib": 100.0,
            "inference_peak_reserved_mib": 200.0,
            "files": files,
        }
        if self.artifact_mutator is not None:
            self.artifact_mutator(document)
        return document

    def _default_parameters(self) -> dict[str, Any]:
        return {
            "prompt": "a calm ambient loop",
            "duration": 10.0,
            "seed": self.resolved_seed,
            "steps": 8,
            "model": MODEL,
            "mode": "text-to-audio",
            "input_id": None,
            "init_noise_level": None,
            "regions": None,
            "chunked_decode": None,
            "ogg": True,
        }

    def _job_document(self, entry: dict[str, Any]) -> dict[str, Any]:
        parameters = (
            self.job_parameters_override
            if self.job_parameters_override is not None
            else self.last_job_parameters or self._default_parameters()
        )
        status = entry.get("status", "queued")
        stage = entry.get("stage", status)
        document: dict[str, Any] = {
            "job_id": self.job_id_override
            if self.job_id_override is not None
            else self.job_id,
            "status": status,
            "stage": stage,
            "completed_steps": entry.get("completed_steps", 0),
            "parameters": parameters,
            "created_at": "2026-12-26T00:00:00Z",
            "updated_at": "2026-12-26T00:00:01Z",
            "error": entry.get("error"),
            "artifact": None,
        }
        if status == "succeeded":
            document["artifact"] = self.artifact_document()
        if self.job_document_mutator is not None:
            self.job_document_mutator(document)
        return document

    # -- transport -------------------------------------------------------
    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method
        if path == "/health" and method == "GET":
            if self.health_error is not None:
                raise self.health_error
            if self.health_status != 200:
                return _json_response(self.health_status, {"detail": "health"})
            if self.health_raw is not None:
                return httpx.Response(200, content=self.health_raw)
            body: dict[str, Any] = {
                "status": self.health_status_value,
                "cuda_available": self.health_cuda,
                "default_model_cached": True,
                "loaded_model": None,
                "service_max_duration": self.health_extra_service_max_duration,
            }
            return _json_response(200, body)

        if not self._auth_ok(request):
            return _json_response(401, {"detail": "unauthorized"})

        if path == "/models" and method == "GET":
            if self.models_error is not None:
                raise self.models_error
            if self.models_status != 200:
                return _json_response(self.models_status, {"detail": "models"})
            if self.models_raw is not None:
                return httpx.Response(200, content=self.models_raw)
            return _json_response(
                200,
                {
                    "default_model": MODEL,
                    "implementation_revision": self.models_implementation_revision,
                    "idle_unload_seconds": 60,
                    "models": self.models,
                },
            )

        if path == "/models/load" and method == "POST":
            self.load_requests.append(request)
            return _json_response(404, {"detail": "not found"})

        if path == "/models/unload" and method == "POST":
            return _json_response(
                self.unload_status, {"before": {}, "after": {}}
            )

        if path == "/audio/generate" and method == "POST":
            self.generate_requests.append(request)
            if self.generate_error is not None:
                raise self.generate_error
            if self.generate_raw is not None:
                return httpx.Response(202, content=self.generate_raw)
            if self.generate_status not in (200, 201, 202):
                return _json_response(
                    self.generate_status, {"detail": "generate"}
                )
            body = json.loads(request.content)
            raw_prompt = body.get("prompt")
            if not isinstance(raw_prompt, str):
                return _json_response(422, {"detail": "prompt is required"})
            # Reproduce the fixed service's GenerateRequest
            # (str_strip_whitespace=True, min_length=1, max_length=2000).
            prompt = raw_prompt.strip()
            if not prompt or len(prompt) > 2000:
                return _json_response(422, {"detail": "prompt is invalid"})
            duration = body.get("duration", 10)
            parameters = {
                "prompt": prompt,
                "duration": float(duration),
                "seed": body.get("seed", self.resolved_seed),
                "steps": body.get("steps", 8),
                "model": body.get("model", MODEL),
                "mode": body.get("mode", "text-to-audio"),
                "input_id": None,
                "init_noise_level": None,
                "regions": None,
                "chunked_decode": None,
                "ogg": body.get("ogg", False),
            }
            self.last_job_parameters = parameters
            accepted = {
                "job_id": self.job_id,
                "status": "queued",
                "stage": "queued",
                "completed_steps": 0,
                "parameters": parameters,
                "created_at": "2026-12-26T00:00:00Z",
                "updated_at": "2026-12-26T00:00:00Z",
                "error": None,
                "artifact": None,
            }
            return _json_response(202, accepted)

        if path == f"/jobs/{self.job_id}/cancel" and method == "POST":
            if self.cancel_status in (200, 201, 202, 204):
                self.cancel_requested = True
            return _json_response(
                self.cancel_status,
                self._job_document({"status": "cancelling", "stage": "sampling"}),
            )

        if path == f"/jobs/{self.job_id}" and method == "GET":
            if self.job_error is not None:
                raise self.job_error
            if self.job_status_override != 200:
                return _json_response(
                    self.job_status_override, {"detail": "job"}
                )
            if self.job_raw is not None:
                return httpx.Response(200, content=self.job_raw)
            if self.cancel_requested:
                self.cancel_polls += 1
                if self.cancel_mode == "stuck":
                    return _json_response(
                        200,
                        self._job_document(
                            {"status": "cancelling", "stage": "sampling"}
                        ),
                    )
                if self.cancel_mode == "cancelling" and self.cancel_polls < 2:
                    return _json_response(
                        200,
                        self._job_document(
                            {"status": "cancelling", "stage": "sampling"}
                        ),
                    )
                return _json_response(
                    200,
                    self._job_document(
                        {
                            "status": "cancelled",
                            "stage": "cancelled",
                            "completed_steps": 2,
                        }
                    ),
                )
            entry = self.job_script[min(self.job_index, len(self.job_script) - 1)]
            self.job_index += 1
            return _json_response(200, self._job_document(entry))

        if path == f"/artifacts/{self.job_id}/metadata" and method == "GET":
            if self.metadata_error is not None:
                raise self.metadata_error
            if self.metadata_status != 200:
                return _json_response(
                    self.metadata_status, {"detail": "metadata"}
                )
            if self.metadata_raw is not None:
                return httpx.Response(200, content=self.metadata_raw)
            if self.metadata_override is not None:
                return _json_response(200, self.metadata_override)
            return _json_response(200, self.artifact_document())

        if path == f"/artifacts/{self.job_id}" and method == "GET":
            if self.download_error is not None:
                raise self.download_error
            format_name = request.url.params.get("format")
            if format_name == "wav":
                headers = (
                    {"content-type": self.wav_content_type}
                    if self.wav_content_type is not None
                    else {}
                )
                return httpx.Response(
                    200,
                    content=self.wav if self.wav_override is None else self.wav_override,
                    headers=headers,
                )
            if format_name == "ogg":
                headers = (
                    {"content-type": self.ogg_content_type}
                    if self.ogg_content_type is not None
                    else {}
                )
                return httpx.Response(
                    200,
                    content=self.ogg if self.ogg_override is None else self.ogg_override,
                    headers=headers,
                )
            return httpx.Response(404)

        if path == "/models/load":
            self.load_requests.append(request)
        return _json_response(404, {"detail": "not found"})


def make_native_adapter(
    tmp_path: Path, upstream: NativeUpstream, **overrides: object
) -> StableAudioAdapter:
    token_file = tmp_path / "stable-audio.token"
    token_file.write_text(NATIVE_TOKEN, encoding="utf-8")
    token_file.chmod(0o600)
    settings: dict[str, object] = {
        "protocol": "native",
        "enabled": True,
        "base_url": "http://127.0.0.1:8321",
        "token_file": str(token_file),
        "installation": "installed",
        "availability": "ready",
        "peak_vram_mib": 5120,
        "model": MODEL,
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "implementation_revision": IMPLEMENTATION_REVISION,
        "service_max_duration": 30,
        "request_timeout_seconds": 5,
        "poll_interval_seconds": 0.001,
        "cancel_confirm_seconds": 0.05,
        "readiness_seconds": 0,
    }
    settings.update(overrides)
    return StableAudioAdapter(
        "stable-audio", settings, transport=httpx.MockTransport(upstream)
    )


def _duration(adapter: StableAudioAdapter) -> dict[str, Any]:
    return dict(
        adapter.describe()[0]["input_schema"]["properties"]["duration"]
    )


def _paths(upstream: NativeUpstream) -> list[str]:
    return [request.url.path for request in upstream.requests]


# -- fixtures and identity -------------------------------------------------
def test_native_openapi_fixture_matches_pinned_source_hash_and_paths() -> None:
    raw = (
        REPO_ROOT / "ops" / "stable-audio" / "openapi.native.fixture.json"
    ).read_text(encoding="utf-8")
    document = json.loads(raw)
    compact = json.dumps(document, separators=(",", ":"))
    assert hashlib.sha256(compact.encode()).hexdigest() == OPENAPI_COMPACT_SHA256
    validate_openapi(document)
    assert document["info"] == {
        "title": "Stable Audio 3 Local API",
        "description": "Audio generation for games. Powered by Stability AI.",
        "version": "0.1.0",
    }
    assert set(document["paths"]) == {
        "/health",
        "/models",
        "/models/unload",
        "/audio/generate",
        "/jobs/{job_id}",
        "/jobs/{job_id}/cancel",
        "/artifacts/{artifact_id}/metadata",
        "/artifacts/{artifact_id}",
    }
    assert "/models/load" not in document["paths"]
    schemas = document["components"]["schemas"]
    assert "files" in schemas["Artifact"]["required"]
    assert "artifacts" not in schemas["Artifact"]["properties"]
    assert schemas["Artifact"]["properties"]["implementation_revision"]["default"] == (
        IMPLEMENTATION_REVISION
    )
    assert schemas["Job"]["properties"]["status"]["enum"] == [
        "queued",
        "running",
        "cancelling",
        "cancelled",
        "succeeded",
        "failed",
    ]


def test_native_response_fixture_has_the_documented_fields() -> None:
    responses = json.loads(
        (
            REPO_ROOT
            / "ops"
            / "stable-audio"
            / "native.responses.fixture.json"
        ).read_text(encoding="utf-8")
    )
    assert responses["source"]["openapi_compact_sha256"] == OPENAPI_COMPACT_SHA256
    health = responses["health"]
    assert set(health) == {
        "status",
        "cuda_available",
        "default_model_cached",
        "loaded_model",
    }
    assert "service_max_duration" not in health
    models = responses["models"]
    assert models["implementation_revision"] == IMPLEMENTATION_REVISION
    entry = models["models"][0]
    assert {
        "id",
        "repo",
        "revision",
        "use",
        "official_max_duration",
        "service_max_duration",
        "cached",
        "loaded",
    } <= set(entry)
    artifact = responses["artifact"]
    assert artifact["artifact_id"] == responses["job_queued"]["job_id"]
    assert "artifacts" not in artifact
    assert {"format", "path", "download_url", "bytes"} == set(artifact["files"][0])
    assert "sha256" not in artifact["files"][0]
    assert responses["job_interrupted"]["error"]["code"] == "interrupted"


def test_extended_protocol_remains_the_default() -> None:
    upstream = NativeUpstream()
    # Constructing without ``protocol`` uses extended; the native upstream has
    # no /models/load, so a load attempt must still send the extended POST.
    token_file = Path("/tmp/nonexistent-native-default-token")
    adapter = StableAudioAdapter(
        "stable-audio",
        {
            "enabled": True,
            "base_url": "http://127.0.0.1:8321",
            "token_file": str(token_file),
            "model": MODEL,
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
        },
        transport=httpx.MockTransport(upstream),
    )
    try:
        assert adapter.protocol == "extended"
    finally:
        asyncio.run(adapter.aclose())


# -- native health, load and progress -------------------------------------
async def test_native_load_is_readiness_only_and_generates_lazily(
    tmp_path, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={
            "prompt": "a calm ambient loop",
            "duration": 20,
            "steps": 8,
            "ogg": True,
            "seed": None,
        },
    )
    try:
        assert await adapter.health() == "ok"
        # Native ignores /health's extra duration field and uses /models: 3 s.
        assert adapter.last_health is not None
        assert adapter.last_health["max_duration"] == 3.0
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0

        await adapter.load(plan)
        result, progress = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()

    assert upstream.load_requests == []
    assert _paths(upstream).count("/models/load") == 0
    assert len(upstream.generate_requests) == 1
    request = upstream.generate_requests[0]
    assert request.headers["content-length"] == str(len(request.content))
    body = json.loads(request.content)
    assert body == {
        "model": MODEL,
        "mode": "text-to-audio",
        "prompt": "a calm ambient loop",
        "duration": 3.0,
        "steps": 8,
        "ogg": True,
    }
    # The upstream resolved the omitted seed; the adapter records that value.
    assert result.seed == upstream.resolved_seed
    assert result.effective_parameters == {
        "prompt": "a calm ambient loop",
        "duration": 3.0,
        "steps": 8,
        "ogg": True,
        "model": MODEL,
        "mode": "text-to-audio",
        "seed": upstream.resolved_seed,
    }
    assert result.actual_model_revision == MODEL_REVISION
    assert [item.role for item in result.artifacts] == ["source", "derived"]
    assert [item.relative_path for item in result.artifacts] == [
        "audio.wav",
        "audio.ogg",
    ]
    for artifact, data in zip(result.artifacts, (upstream.wav, upstream.ogg)):
        assert artifact.metadata["digest_source"] == "local_sha256"
        assert artifact.metadata["upstream_sha256_verified"] is False
        assert artifact.metadata["sha256"] == hashlib.sha256(data).hexdigest()
        assert artifact.metadata["bytes"] == len(data)
    assert result.artifacts[0].metadata["sample_rate"] == 8000
    assert (plan.staging / "audio.wav").read_bytes() == upstream.wav
    assert (plan.staging / "audio.ogg").read_bytes() == upstream.ogg
    parse_wav(upstream.wav)
    parse_ogg(upstream.ogg)

    pairs = [(item.stage, item.percent) for item in progress]
    assert ("submitted", 0.0) in pairs
    assert ("loading", None) in pairs
    assert ("sampling", 25.0) in pairs
    assert ("sampling", 100.0) in pairs
    assert ("saving", None) in pairs
    assert all(item.phase == "RUNNING" for item in progress)

    requested = [str(item.url) for item in upstream.requests]
    assert all("/etc/passwd" not in url for url in requested)
    assert all("evil.invalid" not in url for url in requested)
    downloads = [
        item for item in upstream.requests if item.url.path == f"/artifacts/{JOB_ID}"
    ]
    assert {item.url.params.get("format") for item in downloads} == {"wav", "ogg"}
    assert NATIVE_TOKEN not in caplog.text
    assert NATIVE_TOKEN not in str(result.effective_parameters)


async def test_native_explicit_seed_and_wav_only(tmp_path) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "seeded", "duration": 1, "seed": 7, "ogg": False},
    )
    try:
        await adapter.load(plan)
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    body = json.loads(upstream.generate_requests[0].content)
    assert body["seed"] == 7
    assert body["duration"] == 1.0
    assert result.seed == 7
    assert [item.format for item in result.artifacts] == ["wav"]
    assert not (plan.staging / "audio.ogg").exists()
    assert all(
        request.url.params.get("format") != "ogg" for request in upstream.requests
    )
    assert _paths(upstream).count("/models/load") == 0


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda u: setattr(u, "health_status_value", "degraded"), id="health-status-bad"),
        pytest.param(lambda u: setattr(u, "health_status_value", None), id="health-status-missing"),
        pytest.param(lambda u: setattr(u, "health_status_value", 1), id="health-status-type"),
        pytest.param(lambda u: setattr(u, "health_cuda", False), id="cuda-false"),
        pytest.param(lambda u: setattr(u, "health_cuda", None), id="cuda-missing"),
        pytest.param(lambda u: setattr(u, "health_cuda", 1), id="cuda-not-bool"),
        pytest.param(lambda u: setattr(u, "health_raw", b"not json"), id="health-malformed"),
        pytest.param(lambda u: setattr(u, "models_status", 401), id="models-401"),
        pytest.param(lambda u: setattr(u, "models_status", 403), id="models-403"),
        pytest.param(lambda u: setattr(u, "models_status", 503), id="models-503"),
        pytest.param(lambda u: setattr(u, "models_raw", b"not json"), id="models-malformed"),
        pytest.param(lambda u: setattr(u, "models_implementation_revision", "other"), id="impl-mismatch"),
        pytest.param(lambda u: setattr(u, "models_implementation_revision", None), id="impl-missing"),
        pytest.param(lambda u: setattr(u, "models", []), id="models-empty"),
        pytest.param(lambda u: u.models[0].update({"id": "other"}), id="model-id-mismatch"),
        pytest.param(lambda u: u.models[0].update({"repo": "other/repo"}), id="repo-mismatch"),
        pytest.param(lambda u: u.models[0].update({"revision": "other"}), id="revision-mismatch"),
        pytest.param(lambda u: u.models[0].update({"cached": False}), id="uncached"),
        pytest.param(lambda u: u.models[0].pop("service_max_duration"), id="bound-missing"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": True}), id="bound-bool"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": "3"}), id="bound-string"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": float("nan")}), id="bound-nan"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": float("inf")}), id="bound-inf"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": 0.4}), id="bound-low"),
        pytest.param(lambda u: u.models[0].update({"service_max_duration": 600.1}), id="bound-high"),
        pytest.param(lambda u: u.models.append(dict(u.models[0])), id="duplicate-entry"),
    ],
)
async def test_native_degraded_observations_never_qualify(tmp_path, mutate) -> None:
    upstream = NativeUpstream()
    mutate(upstream)
    adapter = make_native_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"prompt": "degraded", "duration": 1})
    try:
        health = await adapter.health()
        assert health == "degraded"
        assert adapter.qualified is False
        assert _duration(adapter)["maximum"] == 30.0
        assert adapter.last_health is not None
        assert adapter.last_health["qualified"] is False
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert _paths(upstream).count("/models/load") == 0
    assert upstream.generate_requests == []


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"model": None}, id="missing-model"),
        pytest.param({"model_repo": None}, id="missing-repo"),
        pytest.param({"model_revision": None}, id="missing-revision"),
        pytest.param({"implementation_revision": None}, id="missing-implementation"),
        pytest.param({"model_revision": "other"}, id="revision-pin-mismatch"),
        pytest.param({"implementation_revision": "other"}, id="impl-pin-mismatch"),
        pytest.param({"model_repo": "other/repo"}, id="repo-pin-mismatch"),
    ],
)
async def test_native_requires_complete_matching_pins(tmp_path, overrides) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream, **overrides)
    plan = stable_plan(tmp_path, parameters={"prompt": "pins", "duration": 1})
    try:
        assert adapter.cold_start_ready() is False
        assert await adapter.health() == "degraded"
        assert adapter.qualified is False
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert upstream.generate_requests == []
    assert _paths(upstream).count("/models/load") == 0


async def test_native_cold_start_ready_requires_complete_local_pins(tmp_path) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream, unit="creation-audio-fixture.service")
    try:
        assert adapter.cold_start_ready() is True
        assert upstream.requests == []
    finally:
        await adapter.aclose()
    for overrides in (
        {"model": None},
        {"model_repo": None},
        {"model_revision": None},
        {"implementation_revision": None},
        {"unit": None},
    ):
        upstream = NativeUpstream()
        settings = {"unit": "creation-audio-fixture.service"}
        settings.update(overrides)
        adapter = make_native_adapter(tmp_path, upstream, **settings)
        try:
            assert adapter.cold_start_ready() is False
            assert upstream.requests == []
        finally:
            await adapter.aclose()


async def test_native_probe_local_publication_and_qualified_bound(tmp_path) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"prompt": "probe-local", "duration": 1})
    try:
        assert await adapter.health() == "ok"
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0

        # A degraded probe cannot replace the earlier qualified bound.
        upstream.models_status = 503
        assert await adapter.health() == "degraded"
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0
        assert adapter.last_health is not None
        assert adapter.last_health["qualified"] is False

        # A fully ok probe with a wider bound publishes it.
        upstream.models_status = 200
        upstream.models[0]["service_max_duration"] = 5
        assert await adapter.health() == "ok"
        assert _duration(adapter)["maximum"] == 5.0
        assert _duration(adapter)["default"] == 5.0

        # A load attempt starts unqualified; degraded failure keeps configured 30.
        upstream.models[0]["service_max_duration"] = 3
        await adapter.load(plan)
        assert adapter.qualified is True
        assert _duration(adapter)["maximum"] == 3.0
        upstream.models_implementation_revision = "other"
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
        assert caught.value.code == "MODEL_UNAVAILABLE"
        assert adapter.qualified is False
        assert _duration(adapter)["maximum"] == 30.0
        assert adapter.last_health is not None
        assert adapter.last_health["status"] == "degraded"
        assert adapter.last_health["max_duration"] == 3.0
        assert adapter.last_health["qualified"] is False
    finally:
        await adapter.aclose()


async def test_native_health_offline_on_transport_error_and_health_5xx(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.health_error = httpx.ConnectError("refused")
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "offline", "duration": 1})
    try:
        assert await adapter.health() == "offline"
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert _paths(upstream).count("/models/load") == 0
    assert upstream.generate_requests == []

    upstream = NativeUpstream()
    upstream.health_status = 500
    adapter = make_native_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "offline"
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    # An explicit 5xx answer is mapped by the existing upstream-status rule;
    # no load or generation POST is attempted.
    assert caught.value.code == "UPSTREAM_ERROR"
    assert _paths(upstream).count("/models/load") == 0
    assert upstream.generate_requests == []


async def test_native_cancelling_state_remains_a_running_poll_state(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": "queued", "stage": "queued", "completed_steps": 0},
        {"status": "running", "stage": "loading", "completed_steps": 0},
        {"status": "cancelling", "stage": "sampling", "completed_steps": 2},
        {"status": "cancelled", "stage": "cancelled", "completed_steps": 2},
    ]
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "cancel-state", "duration": 1})
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "CANCELLED"
    assert _paths(upstream).count("/models/load") == 0


# -- native collection validation -----------------------------------------
def _mutate_metadata(upstream: NativeUpstream, mutate) -> dict[str, Any]:
    document = upstream.artifact_document()
    mutate(document)
    return document


def _metadata_mutator(mutate):
    def apply(upstream: NativeUpstream) -> None:
        upstream.artifact_mutator = mutate

    return apply


def _job_mutator(mutate):
    def apply(upstream: NativeUpstream) -> None:
        upstream.job_document_mutator = mutate

    return apply


def _parameter_change(field: str, value: object):
    def mutate(document: dict[str, Any]) -> None:
        document["parameters"][field] = value

    return mutate


def _file_change(mutate):
    def apply(document: dict[str, Any]) -> None:
        mutate(document["files"])

    return apply


def _update(field: str, value: object):
    def mutate(document: dict[str, Any]) -> None:
        document[field] = value

    return mutate


def _pop(field: str):
    def mutate(document: dict[str, Any]) -> None:
        document.pop(field, None)

    return mutate


@pytest.mark.parametrize(
    ("name", "install"),
    [
        pytest.param(
            "terminal-job-id-mismatch",
            _job_mutator(_update("job_id", "22222222-2222-4222-8222-222222222222")),
            id="terminal-job-id-mismatch",
        ),
        pytest.param(
            "job-parameters-prompt",
            _job_mutator(_parameter_change("prompt", "other")),
            id="job-parameters-prompt",
        ),
        pytest.param(
            "job-parameters-seed",
            _job_mutator(_parameter_change("seed", 999)),
            id="job-parameters-seed",
        ),
        pytest.param(
            "metadata-seed-mismatch",
            _metadata_mutator(_parameter_change("seed", 999)),
            id="metadata-seed-mismatch",
        ),
        pytest.param(
            "metadata-model-mismatch",
            _metadata_mutator(_update("model", "other")),
            id="metadata-model-mismatch",
        ),
        pytest.param(
            "metadata-repo-mismatch",
            _metadata_mutator(_update("model_repo", "other/repo")),
            id="metadata-repo-mismatch",
        ),
        pytest.param(
            "metadata-revision-mismatch",
            _metadata_mutator(_update("model_revision", "other")),
            id="metadata-revision-mismatch",
        ),
        pytest.param(
            "metadata-impl-mismatch",
            _metadata_mutator(_update("implementation_revision", "other")),
            id="metadata-impl-mismatch",
        ),
        pytest.param(
            "metadata-artifact-id-mismatch",
            _metadata_mutator(_update("artifact_id", "other")),
            id="metadata-artifact-id-mismatch",
        ),
        pytest.param(
            "metadata-missing-duration",
            _metadata_mutator(_pop("duration_seconds")),
            id="metadata-missing-duration",
        ),
        pytest.param(
            "metadata-duration-type",
            _metadata_mutator(_update("duration_seconds", "2")),
            id="metadata-duration-type",
        ),
        pytest.param(
            "metadata-duration-nan",
            _metadata_mutator(_update("duration_seconds", float("nan"))),
            id="metadata-duration-nan",
        ),
        pytest.param(
            "metadata-sample-rate-bool",
            _metadata_mutator(_update("sample_rate", True)),
            id="metadata-sample-rate-bool",
        ),
        pytest.param(
            "metadata-channels-zero",
            _metadata_mutator(_update("channels", 0)),
            id="metadata-channels-zero",
        ),
        pytest.param(
            "metadata-peak-negative",
            _metadata_mutator(_update("peak_amplitude", -1)),
            id="metadata-peak-negative",
        ),
        pytest.param(
            "metadata-missing-metric",
            _metadata_mutator(_pop("inference_seconds")),
            id="metadata-missing-metric",
        ),
        pytest.param(
            "metadata-files-empty",
            _metadata_mutator(_update("files", [])),
            id="metadata-files-empty",
        ),
        pytest.param(
            "metadata-files-type",
            _metadata_mutator(_update("files", "wav")),
            id="metadata-files-type",
        ),
        pytest.param(
            "metadata-unknown-format",
            _metadata_mutator(
                _file_change(
                    lambda files: files.append(
                        {
                            "format": "mp3",
                            "path": "x",
                            "download_url": "y",
                            "bytes": 1,
                        }
                    )
                )
            ),
            id="metadata-unknown-format",
        ),
        pytest.param(
            "metadata-duplicate-format",
            _metadata_mutator(_file_change(lambda files: files.append(dict(files[0])))),
            id="metadata-duplicate-format",
        ),
        pytest.param(
            "metadata-missing-wav",
            _metadata_mutator(_file_change(lambda files: files.clear())),
            id="metadata-missing-wav",
        ),
        pytest.param(
            "metadata-bytes-zero",
            _metadata_mutator(
                _file_change(lambda files: files[0].update({"bytes": 0}))
            ),
            id="metadata-bytes-zero",
        ),
        pytest.param(
            "metadata-bytes-bool",
            _metadata_mutator(
                _file_change(lambda files: files[0].update({"bytes": True}))
            ),
            id="metadata-bytes-bool",
        ),
        pytest.param(
            "metadata-bytes-over-cap",
            _metadata_mutator(
                _file_change(lambda files: files[0].update({"bytes": 10**9}))
            ),
            id="metadata-bytes-over-cap",
        ),
        pytest.param(
            "metadata-file-missing-path",
            _metadata_mutator(
                _file_change(lambda files: files[0].pop("path", None))
            ),
            id="metadata-file-missing-path",
        ),
        pytest.param(
            "metadata-file-download-url-type",
            _metadata_mutator(
                _file_change(lambda files: files[0].update({"download_url": 1}))
            ),
            id="metadata-file-download-url-type",
        ),
    ],
)
async def test_native_job_and_metadata_must_match_the_request(
    tmp_path, name: str, install
) -> None:
    upstream = NativeUpstream()
    install(upstream)
    adapter = make_native_adapter(tmp_path, upstream, max_artifact_bytes=100_000)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "validate", "duration": 1, "seed": 7, "ogg": False},
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID", name
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()
    assert _paths(upstream).count("/models/load") == 0


async def test_native_resolved_random_seed_is_validated_and_recorded(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.resolved_seed = 123456789
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={
            "prompt": "random seed",
            "duration": 1,
            "ogg": False,
            "seed": None,
        },
    )
    try:
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert result.seed == 123456789
    assert result.effective_parameters["seed"] == 123456789


async def test_native_random_seed_mismatch_between_job_and_metadata_is_invalid(
    tmp_path,
) -> None:
    upstream = NativeUpstream()
    upstream.resolved_seed = 123456789
    upstream.artifact_mutator = _parameter_change("seed", 1)
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={
            "prompt": "random mismatch",
            "duration": 1,
            "ogg": False,
            "seed": None,
        },
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda u: setattr(u, "metadata_status", 404), id="metadata-404"),
        pytest.param(lambda u: setattr(u, "metadata_raw", b"not json"), id="metadata-json"),
        pytest.param(lambda u: setattr(u, "metadata_raw", b"[]"), id="metadata-object"),
        pytest.param(lambda u: setattr(u, "wav_content_type", "text/html"), id="wav-content-type"),
        pytest.param(lambda u: setattr(u, "ogg_content_type", "text/html"), id="ogg-content-type"),
        pytest.param(lambda u: setattr(u, "wav_override", b"RIFFbroken"), id="wav-invalid"),
        pytest.param(lambda u: setattr(u, "ogg_override", b"OggSbroken"), id="ogg-invalid"),
        pytest.param(lambda u: setattr(u, "wav_override", u.wav + b"x"), id="wav-bytes-mismatch"),
        pytest.param(lambda u: setattr(u, "download_error", httpx.ConnectError("down")), id="download-error"),
    ],
)
async def test_native_media_and_metadata_failures_are_artifact_invalid(
    tmp_path, mutate
) -> None:
    upstream = NativeUpstream()
    mutate(upstream)
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "media failure", "duration": 1, "ogg": True},
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    if caught.value.code == "UPSTREAM_ERROR":
        # A transport failure downloading an artifact is an upstream fault.
        assert any(
            request.url.path == f"/artifacts/{JOB_ID}" for request in upstream.requests
        )
    else:
        assert caught.value.code == "ARTIFACT_INVALID"
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()


async def test_native_broken_ogg_never_leaves_a_partial_wav(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.ogg_override = b"OggSbroken"
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "all or nothing", "duration": 1, "ogg": True},
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()


async def test_native_metadata_parameters_must_match_effective_request(tmp_path) -> None:
    for field, value in (
        ("model", "other"),
        ("mode", "audio-to-audio"),
        ("prompt", "other"),
        ("duration", 2.0),
        ("steps", 4),
        ("ogg", True),
        ("seed", 8),
    ):
        upstream = NativeUpstream()
        original = upstream.__call__

        def handler(
            request: httpx.Request,
            *,
            field: str = field,
            value: object = value,
            upstream: NativeUpstream = upstream,
            original=original,
        ) -> httpx.Response:
            if request.url.path.endswith("/metadata"):
                original(request)
                document = upstream.artifact_document()
                document["parameters"][field] = value
                return httpx.Response(200, json=document)
            return original(request)

        adapter = make_native_adapter(tmp_path, upstream)
        plan = stable_plan(
            tmp_path,
            parameters={"prompt": "match", "duration": 1, "seed": 7, "ogg": False},
        )
        assert adapter.client is not None
        adapter.client._transport.handler = handler  # type: ignore[union-attr]
        try:
            with pytest.raises(RuntimeFault) as caught:
                await run_plan(adapter, plan)
        finally:
            await adapter.aclose()
        assert caught.value.code == "ARTIFACT_INVALID", field


# -- native errors, cancellation and timeouts -----------------------------
async def test_native_generate_404_never_falls_back_or_loads(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.generate_status = 404
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "404", "duration": 1})
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert len(upstream.generate_requests) == 1
    assert _paths(upstream).count("/models/load") == 0
    assert upstream.load_requests == []


async def test_native_uncertain_generate_is_one_post_and_upstream_unknown(
    tmp_path,
) -> None:
    for error in (httpx.ReadTimeout("timeout"), httpx.ReadError("lost")):
        upstream = NativeUpstream()
        upstream.generate_error = error
        adapter = make_native_adapter(tmp_path, upstream)
        plan = stable_plan(tmp_path, parameters={"prompt": "lost", "duration": 1})
        try:
            with pytest.raises(RuntimeFault) as caught:
                await run_plan(adapter, plan)
        finally:
            await adapter.aclose()
        assert caught.value.code == "UPSTREAM_UNKNOWN"
        assert len(upstream.generate_requests) == 1
        assert _paths(upstream).count("/models/load") == 0


@pytest.mark.parametrize(
    ("status", "stage", "error", "code", "message"),
    [
        ("failed", "failed", {"code": "cuda_oom", "message": "x"}, "UPSTREAM_ERROR", "The audio service reported a failed job"),
        ("failed", "failed", {"code": "interrupted", "message": "x"}, "UPSTREAM_ERROR", "The upstream job was interrupted"),
        ("cancelled", "cancelled", None, "CANCELLED", "The job was cancelled"),
    ],
)
async def test_native_terminal_job_faults(
    tmp_path, status: str, stage: str, error: object, code: str, message: str
) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": status, "stage": stage, "completed_steps": 0, "error": error}
    ]
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "terminal", "duration": 1})
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == code
    assert caught.value.public_message == message
    assert _paths(upstream).count("/models/load") == 0


async def test_native_cancel_confirms_through_terminal_get(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": "running", "stage": "sampling", "completed_steps": 1}
    ] * 1000
    upstream.cancel_mode = "cancelling"
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "cancel", "duration": 1})
    started = asyncio.Event()
    progress: list[Progress] = []

    async def emit(item: Progress) -> None:
        progress.append(item)
        if item.stage == "sampling":
            started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await adapter.cancel(plan.fence)
        with pytest.raises(RuntimeFault) as caught:
            await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeFault):
            await task
        await adapter.aclose()
    assert caught.value.code == "CANCELLED"
    assert any(
        item.url.path == f"/jobs/{JOB_ID}/cancel" and item.method == "POST"
        for item in upstream.requests
    )
    assert any(
        item.url.path == f"/jobs/{JOB_ID}" and item.method == "GET"
        for item in upstream.requests
    )
    assert upstream.cancel_polls >= 2
    assert _paths(upstream).count("/models/load") == 0


async def test_native_unconfirmed_cancel_raises_cleanup_unverified(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": "running", "stage": "sampling", "completed_steps": 1}
    ] * 1000
    upstream.cancel_mode = "stuck"
    adapter = make_native_adapter(tmp_path, upstream, cancel_confirm_seconds=0.03)
    plan = stable_plan(tmp_path, parameters={"prompt": "cancel stuck", "duration": 1})
    started = asyncio.Event()

    async def emit(item: Progress) -> None:
        if item.stage == "sampling":
            started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(RuntimeFault) as caught:
            await adapter.cancel(plan.fence)
        assert caught.value.code == "CLEANUP_UNVERIFIED"
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeFault):
            await task
        await adapter.aclose()


async def test_native_cancel_404_is_not_cancellation_proof(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": "running", "stage": "sampling", "completed_steps": 1}
    ] * 1000
    adapter = make_native_adapter(tmp_path, upstream, cancel_confirm_seconds=0.02)
    plan = stable_plan(tmp_path, parameters={"prompt": "cancel 404", "duration": 1})
    started = asyncio.Event()

    async def emit(item: Progress) -> None:
        if item.stage == "sampling":
            started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        original = upstream.__call__
        upstream.job_status_override = 404
        # Keep the polling GET working while the cancellation confirmation GET
        # observes 404: cancel() is called after the run has a job id.
        with pytest.raises(RuntimeFault) as caught:
            await adapter.cancel(plan.fence)
        assert caught.value.code == "CLEANUP_UNVERIFIED"
    finally:
        upstream.job_status_override = 200
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeFault):
            await task
        await adapter.aclose()


async def test_native_cancel_before_run_prevents_generate(tmp_path) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"prompt": "precancel", "duration": 1})
    try:
        await adapter.cancel(plan.fence)
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "CANCELLED"
    assert upstream.generate_requests == []
    assert _paths(upstream).count("/models/load") == 0


async def test_native_generate_timeout_maps_to_timeout(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.job_script = [
        {"status": "running", "stage": "sampling", "completed_steps": 1}
    ] * 10_000
    adapter = make_native_adapter(tmp_path, upstream, poll_interval_seconds=0.05)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "timeout", "duration": 1},
        timeout_seconds=1,
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await asyncio.wait_for(run_plan(adapter, plan), timeout=2)
    finally:
        await adapter.aclose()
    assert caught.value.code == "TIMEOUT"


async def test_native_unload_treats_409_as_non_fatal(tmp_path) -> None:
    upstream = NativeUpstream()
    upstream.unload_status = 409
    adapter = make_native_adapter(tmp_path, upstream)
    try:
        await adapter.unload()
        assert _paths(upstream) == ["/models/unload"]
    finally:
        await adapter.aclose()


# -- A16-D03 prompt normalization -----------------------------------------
async def test_native_prompt_is_stripped_for_send_and_provenance(tmp_path) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "\t  padded prompt  \n", "duration": 1, "ogg": False},
    )
    try:
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert json.loads(upstream.generate_requests[0].content)["prompt"] == (
        "padded prompt"
    )
    assert upstream.last_job_parameters["prompt"] == "padded prompt"
    assert result.effective_parameters["prompt"] == "padded prompt"
    assert upstream.artifact_document()["parameters"]["prompt"] == "padded prompt"


@pytest.mark.parametrize("prompt", ["", "   ", "\t\n", " \u3000 "])
async def test_native_whitespace_only_prompt_is_invalid_before_generate(
    tmp_path, prompt: str
) -> None:
    upstream = NativeUpstream()
    adapter = make_native_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path, parameters={"prompt": prompt, "duration": 1, "ogg": False}
    )
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "INVALID_INPUT"
    assert upstream.generate_requests == []
    assert upstream.requests == []
    assert _paths(upstream).count("/models/load") == 0


async def test_native_rejects_arbitrary_upstream_prompt_changes(tmp_path) -> None:
    for changed in ("padded prompt ", " padded prompt", "padded  prompt", "other"):
        upstream = NativeUpstream()
        upstream.artifact_mutator = _parameter_change("prompt", changed)
        adapter = make_native_adapter(tmp_path, upstream)
        plan = stable_plan(
            tmp_path,
            parameters={"prompt": "  padded prompt  ", "duration": 1, "ogg": False},
        )
        try:
            with pytest.raises(RuntimeFault) as caught:
                await run_plan(adapter, plan)
        finally:
            await adapter.aclose()
        assert caught.value.code == "ARTIFACT_INVALID", changed


async def test_extended_prompt_is_not_stripped(tmp_path) -> None:
    from tests.backends.test_stable_audio_http import (
        Upstream as ExtendedUpstream,
        make_adapter,
    )

    upstream = ExtendedUpstream()
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(
        tmp_path,
        parameters={"prompt": "  padded prompt  ", "duration": 1, "ogg": False},
    )
    try:
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert json.loads(upstream.generate_requests[0].content)["prompt"] == (
        "  padded prompt  "
    )
    assert result.effective_parameters["prompt"] == "  padded prompt  "


# -- invalid protocol defense in depth ------------------------------------
@pytest.mark.parametrize(
    "protocol",
    ["", "NATIVE", " native", "native ", "unknown", None, 1, True, ["native"]],
)
def test_direct_adapter_invalid_protocol_fails_before_client_creation(
    tmp_path, monkeypatch, protocol: object
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise AssertionError("HTTP client must not be created")

    from studio.backends import stable_audio as module

    monkeypatch.setattr(module.httpx, "AsyncClient", explode)
    with pytest.raises((ValueError, RuntimeError)):
        StableAudioAdapter(
            "stable-audio",
            {
                "protocol": protocol,
                "enabled": True,
                "base_url": "http://127.0.0.1:8321",
                "model": MODEL,
                "model_repo": MODEL_REPO,
                "model_revision": MODEL_REVISION,
                "implementation_revision": IMPLEMENTATION_REVISION,
            },
        )


def test_direct_adapter_valid_protocols_construct(tmp_path) -> None:
    for protocol in ("native", "extended"):
        adapter = StableAudioAdapter(
            "stable-audio",
            {
                "protocol": protocol,
                "enabled": False,
                "base_url": "http://127.0.0.1:8321",
            },
        )
        try:
            assert adapter.protocol == protocol
            assert adapter.client is None
        finally:
            asyncio.run(adapter.aclose())
