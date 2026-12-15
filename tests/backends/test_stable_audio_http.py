"""A15: Stable Audio HTTP adapter driven entirely by httpx.MockTransport."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import struct
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from studio.backends.media import seed_digest, synth_samples, wav_bytes
from studio.backends.stable_audio import StableAudioAdapter
from studio.contracts.runtime import Progress, RuntimeFault
from studio.core import schema
from tests.backends.audio_fixtures import ogg_vorbis_fixture
from tests.backends.conftest import make_plan, parse_ogg, parse_wav, run_plan

REPO_ROOT = Path(__file__).resolve().parents[2]
TOKEN = "fixture-stable-audio-token-0000000000000001"
MODEL_REPO = "stabilityai/stable-audio-3-medium"
MODEL_REVISION = "fixture-revision-1"


def _wav_fixture() -> bytes:
    return wav_bytes(synth_samples(seed_digest("stable-audio-fixture", 1)))


def _ogg_fixture() -> bytes:
    return ogg_vorbis_fixture()


class Upstream:
    """A stateful fake of the fixture contract."""

    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.requests: list[httpx.Request] = []
        self.generate_requests: list[httpx.Request] = []
        self.job_states = ["queued", "running", "running", "succeeded"]
        self.job_index = 0
        self.health_status = 200
        self.models_status = 200
        self.load_status = 200
        self.generate_status = 202
        self.cancel_status = 202
        self.unload_status = 409
        self.job_status = 200
        self.metadata_status = 200
        self.health_error: Exception | None = None
        self.generate_error: Exception | None = None
        self.job_error: Exception | None = None
        self.metadata_error: Exception | None = None
        self.download_error: Exception | None = None
        self.generate_raw: bytes | None = None
        self.job_raw: bytes | None = None
        self.metadata_override: dict[str, Any] | None = None
        self.metadata_raw: bytes | None = None
        self.wav_override: bytes | None = None
        self.ogg_override: bytes | None = None
        self.confirm_cancel = True
        self.cancelled = False
        self.health_max_duration = 30
        self.health_cuda = True
        self.health_status_value = "ok"
        self.failure_code = "upstream"
        self.revision = MODEL_REVISION
        self.wav = _wav_fixture()
        self.ogg = _ogg_fixture()
        self.wav_content_type: str | None = "audio/wav"
        self.ogg_content_type: str | None = "audio/ogg"
        self.models: list[dict[str, Any]] = [
            {
                "name": "medium",
                "repo": MODEL_REPO,
                "revision": MODEL_REVISION,
                "cached": True,
                "loaded": False,
            }
        ]
        self.metadata_include_wav = True
        self.metadata_include_ogg = True
        self.metadata_path = "/etc/passwd"
        self.download_url = "http://evil.invalid/secret.wav"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "unauthorized"})
        path = request.url.path
        method = request.method

        if path == "/health" and method == "GET":
            if self.health_error is not None:
                raise self.health_error
            if self.health_status != 200:
                return httpx.Response(self.health_status, json={"status": "degraded"})
            return httpx.Response(
                200,
                json={
                    "status": self.health_status_value,
                    "cuda_available": self.health_cuda,
                    "default_model": "medium",
                    "model_loaded": False,
                    "service_max_duration": self.health_max_duration,
                },
            )

        if path == "/models" and method == "GET":
            if self.models_status != 200:
                return httpx.Response(self.models_status, json={"detail": "unavailable"})
            return httpx.Response(200, json={"models": self.models})

        if path == "/models/load" and method == "POST":
            if self.load_status != 200:
                return httpx.Response(self.load_status, json={"detail": "load"})
            return httpx.Response(
                200, json={"model": "medium", "loaded": True, "revision": self.revision}
            )

        if path == "/models/unload" and method == "POST":
            return httpx.Response(self.unload_status, json={"detail": "unload"})

        if path == "/audio/generate" and method == "POST":
            self.generate_requests.append(request)
            if self.generate_error is not None:
                raise self.generate_error
            if self.generate_raw is not None:
                return httpx.Response(202, content=self.generate_raw)
            if self.generate_status not in (200, 201, 202):
                return httpx.Response(self.generate_status, json={"detail": "generate"})
            return httpx.Response(
                202,
                json={
                    "job_id": "job-1",
                    "state": "queued",
                    "stage": "queued",
                    "revision": self.revision,
                },
            )

        if path == "/jobs/job-1/cancel" and method == "POST":
            if self.cancel_status in (200, 201, 202, 204) and self.confirm_cancel:
                self.cancelled = True
            return httpx.Response(self.cancel_status, json={"detail": "cancel"})

        if path == "/jobs/job-1" and method == "GET":
            if self.job_error is not None:
                raise self.job_error
            if self.job_status != 200:
                return httpx.Response(self.job_status, json={"detail": "job"})
            if self.job_raw is not None:
                return httpx.Response(200, content=self.job_raw)
            if self.cancelled:
                state = "cancelled"
                completed, total, stage = 0, 8, "cancelled"
            else:
                state = self.job_states[min(self.job_index, len(self.job_states) - 1)]
                self.job_index += 1
                if state == "queued":
                    completed, total, stage = 0, 8, "queued"
                elif state in ("running", "processing"):
                    completed, total, stage = min(self.job_index, 8), 8, "inference"
                elif state in ("succeeded", "completed", "done"):
                    completed, total, stage = 8, 8, "completed"
                else:
                    completed, total, stage = 0, 8, state
            payload: dict[str, Any] = {
                "job_id": "job-1",
                "state": state,
                "stage": stage,
                "completed_steps": completed,
                "total_steps": total,
                "seed": 4242,
                "revision": self.revision,
            }
            if state in ("failed", "error", "interrupted"):
                payload["error"] = {"code": self.failure_code}
            return httpx.Response(200, json=payload)

        if path == "/artifacts/job-1/metadata" and method == "GET":
            if self.metadata_error is not None:
                raise self.metadata_error
            if self.metadata_status != 200:
                return httpx.Response(self.metadata_status, json={"detail": "metadata"})
            if self.metadata_raw is not None:
                return httpx.Response(200, content=self.metadata_raw)
            if self.metadata_override is not None:
                return httpx.Response(200, json=self.metadata_override)
            artifacts = []
            if self.metadata_include_wav:
                artifacts.append(
                    {
                        "format": "wav",
                        "bytes": len(self.wav),
                        "sha256": hashlib.sha256(self.wav).hexdigest(),
                        "path": self.metadata_path,
                        "download_url": self.download_url,
                    }
                )
            if self.metadata_include_ogg:
                artifacts.append(
                    {
                        "format": "ogg",
                        "bytes": len(self.ogg),
                        "sha256": hashlib.sha256(self.ogg).hexdigest(),
                        "path": self.metadata_path,
                        "download_url": self.download_url,
                    }
                )
            return httpx.Response(
                200,
                json={
                    "job_id": "job-1",
                    "seed": 4242,
                    "revision": self.revision,
                    "artifacts": artifacts,
                },
            )

        if path == "/artifacts/job-1" and method == "GET":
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

        return httpx.Response(404, json={"detail": "not found"})


def make_adapter(tmp_path: Path, upstream: Upstream, **overrides: object) -> StableAudioAdapter:
    token_file = tmp_path / "stable-audio.token"
    token_file.write_text(TOKEN, encoding="utf-8")
    token_file.chmod(0o600)
    settings: dict[str, object] = {
        "enabled": True,
        "base_url": "http://127.0.0.1:8321",
        "token_file": str(token_file),
        "installation": "installed",
        "availability": "ready",
        "peak_vram_mib": 5120,
        "model": "medium",
        "model_repo": MODEL_REPO,
        "model_revision": MODEL_REVISION,
        "service_max_duration": 30,
        "request_timeout_seconds": 5,
        "poll_interval_seconds": 0.001,
        "cancel_confirm_seconds": 0.05,
        # No readiness wait by default: these tests deliberately drive
        # unreachable or refusing transports and must stay fast.  The explicit
        # delayed/persistent readiness regressions in
        # ``test_stable_audio_readiness.py`` override it.
        "readiness_seconds": 0,
    }
    settings.update(overrides)
    return StableAudioAdapter(
        "stable-audio", settings, transport=httpx.MockTransport(upstream)
    )


def stable_plan(tmp_path: Path, **overrides: object):
    parameters = {
        "prompt": "a calm ambient loop",
        "duration": 10,
        "seed": 7,
        "steps": 8,
        "ogg": True,
    }
    parameters.update(overrides.pop("parameters", {}))
    overrides.setdefault("timeout_seconds", 5)
    return make_plan(
        tmp_path,
        model_id="stable-audio",
        backend_id="stable-audio",
        lane="gpu",
        parameters=parameters,
        **overrides,
    )


async def test_load_run_collect_and_describe(tmp_path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        await adapter.load(plan)
        result, progress = await run_plan(adapter, plan)
        health = await adapter.health()
        document = dict(adapter.describe()[0])
    finally:
        await adapter.aclose()

    assert health == "ok"
    schema.validate("Model", document)
    assert [item.role for item in result.artifacts] == ["source", "derived"]
    assert result.artifacts[0].relative_path == "audio.wav"
    assert result.artifacts[0].format == "wav"
    assert result.artifacts[0].media_type == "audio/wav"
    assert result.artifacts[1].relative_path == "audio.ogg"
    assert result.artifacts[1].format == "ogg"
    assert result.artifacts[1].parent_paths == ("audio.wav",)
    assert result.seed == 7
    assert result.actual_model_revision == "fixture-revision-1"
    assert result.effective_parameters["duration"] == 10.0
    assert result.effective_parameters["steps"] == 8
    assert result.effective_parameters["ogg"] is True
    assert result.effective_parameters["seed"] == 7
    assert (plan.staging / "audio.wav").read_bytes() == upstream.wav
    assert (plan.staging / "audio.ogg").read_bytes() == upstream.ogg
    assert result.artifacts[0].metadata["bytes"] == len(upstream.wav)
    assert result.artifacts[0].metadata["sha256"] == hashlib.sha256(upstream.wav).hexdigest()
    assert result.artifacts[0].metadata["sample_rate"] == 8000
    assert result.artifacts[1].metadata["bytes"] == len(upstream.ogg)

    assert any(item.stage == "queued" for item in progress)
    assert any(item.stage == "inference" for item in progress)
    assert all(item.phase == "RUNNING" for item in progress)

    assert len(upstream.generate_requests) == 1
    request = upstream.generate_requests[0]
    assert request.headers["content-length"] == str(len(request.content))
    body = json.loads(request.content)
    assert body == {
        "model": "medium",
        "mode": "text-to-audio",
        "prompt": "a calm ambient loop",
        "duration": 10.0,
        "steps": 8,
        "ogg": True,
        "seed": 7,
    }

    requested = [str(item.url) for item in upstream.requests]
    assert all("/etc/passwd" not in url for url in requested)
    assert all("evil.invalid" not in url for url in requested)
    downloads = [
        item for item in upstream.requests if item.url.path == "/artifacts/job-1"
    ]
    assert {item.url.params.get("format") for item in downloads} == {"wav", "ogg"}
    assert any(
        item.url.path == "/artifacts/job-1/metadata" for item in upstream.requests
    )
    assert TOKEN not in caplog.text
    assert TOKEN not in str(result.effective_parameters)


async def test_ogg_false_returns_only_the_wav(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, parameters={"ogg": False})
    try:
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert [item.format for item in result.artifacts] == ["wav"]
    assert not (plan.staging / "audio.ogg").exists()
    assert all(
        request.url.params.get("format") != "ogg" for request in upstream.requests
    )


async def test_duration_is_bounded_by_configuration(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, service_max_duration=5)
    plan = stable_plan(tmp_path, parameters={"duration": 100})
    try:
        await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    body = json.loads(upstream.generate_requests[0].content)
    assert body["duration"] == 5.0


async def test_duration_is_bounded_by_observed_health(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    plan = stable_plan(tmp_path, parameters={"duration": 20})
    try:
        await adapter.load(plan)
        await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    body = json.loads(upstream.generate_requests[0].content)
    assert body["duration"] == 3.0


@pytest.mark.parametrize(
    ("status", "code"),
    [(409, "UPSTREAM_ERROR"), (429, "MODEL_UNAVAILABLE"), (500, "UPSTREAM_ERROR")],
)
async def test_load_maps_upstream_status(tmp_path, status: int, code: str) -> None:
    upstream = Upstream()
    upstream.load_status = status
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == code


@pytest.mark.parametrize(
    ("status", "code"),
    [(409, "UPSTREAM_ERROR"), (429, "MODEL_UNAVAILABLE"), (400, "UPSTREAM_ERROR")],
)
async def test_generate_maps_upstream_status(tmp_path, status: int, code: str) -> None:
    upstream = Upstream()
    upstream.generate_status = status
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == code
    assert len(upstream.generate_requests) == 1


async def test_redirects_are_not_followed(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_status = 302
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"
    assert len(upstream.generate_requests) == 1


async def test_persistent_connect_error_is_model_unavailable(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_error = httpx.ConnectError("connection refused")
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    # S01: a listener that never answers inside the readiness window is an
    # unavailable model, not an upstream error, and nothing was loaded or
    # generated.
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert not any(
        request.url.path == "/models/load" for request in upstream.requests
    )
    assert upstream.generate_requests == []


async def test_read_timeout_after_post_is_unknown(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_error = httpx.ReadTimeout("read timed out")
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_UNKNOWN"
    assert len(upstream.generate_requests) == 1


async def test_lost_post_response_is_unknown_and_not_retried(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_error = httpx.ReadError("connection lost")
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_UNKNOWN"
    assert len(upstream.generate_requests) == 1


async def test_broken_generate_response_is_upstream_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_raw = b"not json"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"
    assert len(upstream.generate_requests) == 1


async def test_broken_job_response_is_upstream_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_raw = b"not json"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"


async def test_lost_job_is_upstream_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_status = 404
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"


async def test_missing_artifact_metadata_is_invalid(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_status = 404
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("failed", "UPSTREAM_ERROR"),
        ("cancelled", "CANCELLED"),
        ("interrupted", "UPSTREAM_ERROR"),
    ],
)
async def test_terminal_job_states(tmp_path, state: str, code: str) -> None:
    upstream = Upstream()
    upstream.job_states = [state]
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == code


async def test_cancel_confirms_through_get(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_states = ["running"] * 100
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    started = asyncio.Event()
    progress: list[Progress] = []

    async def emit(item: Progress) -> None:
        progress.append(item)
        started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await adapter.cancel(plan.fence)
        with pytest.raises(RuntimeFault) as caught:
            await asyncio.wait_for(task, timeout=1)
        assert caught.value.code == "CANCELLED"
        assert any(
            item.url.path == "/jobs/job-1/cancel" and item.method == "POST"
            for item in upstream.requests
        )
        assert any(
            item.url.path == "/jobs/job-1" and item.method == "GET"
            for item in upstream.requests
        )
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeFault):
            await task
        await adapter.aclose()


async def test_cancel_unverified_raises_cleanup_unverified(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_states = ["running"] * 100
    upstream.confirm_cancel = False
    adapter = make_adapter(tmp_path, upstream, cancel_confirm_seconds=0.02)
    plan = stable_plan(tmp_path)
    started = asyncio.Event()

    async def emit(_: Progress) -> None:
        started.set()

    task = asyncio.create_task(adapter.run(plan, emit))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        with pytest.raises(RuntimeFault) as caught:
            await adapter.cancel(plan.fence)
        assert caught.value.code == "CLEANUP_UNVERIFIED"
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeFault):
            await task
        await adapter.aclose()


async def test_cancel_before_run_prevents_generate(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        await adapter.cancel(plan.fence)
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "CANCELLED"
    assert upstream.generate_requests == []


async def test_unload_treats_409_as_non_fatal(tmp_path) -> None:
    upstream = Upstream()
    upstream.unload_status = 409
    adapter = make_adapter(tmp_path, upstream)
    try:
        await adapter.unload()
    finally:
        await adapter.aclose()


async def test_unload_maps_other_errors(tmp_path) -> None:
    upstream = Upstream()
    upstream.unload_status = 500
    adapter = make_adapter(tmp_path, upstream)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.unload()
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"


async def test_health_is_offline_on_transport_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_error = httpx.ConnectError("refused")
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "offline"
    finally:
        await adapter.aclose()


async def test_health_is_degraded_when_models_fail(tmp_path) -> None:
    upstream = Upstream()
    upstream.models_status = 503
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
    finally:
        await adapter.aclose()


async def test_invalid_wav_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.wav_override = b"not a wav"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert not (plan.staging / "audio.wav").exists()


async def test_invalid_ogg_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.ogg_override = b"not ogg"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_metadata_size_mismatch_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_override = {
        "job_id": "job-1",
        "artifacts": [
            {"format": "wav", "bytes": 1, "sha256": "0" * 64},
        ],
    }
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_token_never_appears_in_errors_or_logs(tmp_path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = Upstream()
    upstream.generate_error = httpx.ReadError("lost")
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert TOKEN not in str(caught.value)
    assert TOKEN not in caught.value.public_message
    assert TOKEN not in caplog.text


# -- CS-13: readiness, limits and ownership --------------------------------


def _ogg_pages(data: bytes) -> list[bytes]:
    pages: list[bytes] = []
    position = 0
    while position < len(data):
        segments = data[position + 26]
        body = sum(data[position + 27 : position + 27 + segments])
        end = position + 27 + segments + body
        pages.append(data[position:end])
        position = end
    return pages


async def test_health_degrades_when_models_is_empty(tmp_path) -> None:
    upstream = Upstream()
    upstream.models = []
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
        assert adapter.last_health is not None
        assert adapter.last_health["status"] == "degraded"
        assert adapter.last_health["cached"] is None
    finally:
        await adapter.aclose()


async def test_health_degrades_when_the_configured_repo_is_missing(tmp_path) -> None:
    upstream = Upstream()
    upstream.models = [
        {
            "name": "medium",
            "repo": "stabilityai/another-model",
            "revision": MODEL_REVISION,
            "cached": True,
        }
    ]
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
    finally:
        await adapter.aclose()


async def test_health_degrades_when_the_model_is_not_cached(tmp_path) -> None:
    upstream = Upstream()
    upstream.models[0]["cached"] = False
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
        assert adapter.last_health is not None
        assert adapter.last_health["cached"] is False
    finally:
        await adapter.aclose()


async def test_health_degrades_on_a_revision_mismatch(tmp_path) -> None:
    upstream = Upstream()
    upstream.models[0]["revision"] = "a-different-revision"
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
        assert adapter.last_health is not None
        assert adapter.last_health["revision"] == "a-different-revision"
    finally:
        await adapter.aclose()


async def test_health_degrades_when_cuda_is_unavailable(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_cuda = False
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
        assert adapter.last_health is not None
        assert adapter.last_health["cuda_available"] is False
    finally:
        await adapter.aclose()


async def test_health_degrades_when_cuda_is_not_reported(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_cuda = None
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
    finally:
        await adapter.aclose()


async def test_health_is_offline_when_health_returns_5xx(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_status = 503
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "offline"
    finally:
        await adapter.aclose()


async def test_health_degrades_when_the_status_is_not_ok(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_status_value = "degraded"
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "degraded"
    finally:
        await adapter.aclose()


async def test_health_is_offline_on_a_timeout(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_error = httpx.ReadTimeout("timed out")
    adapter = make_adapter(tmp_path, upstream)
    try:
        assert await adapter.health() == "offline"
    finally:
        await adapter.aclose()


async def test_health_records_the_observed_limit_and_last_health(tmp_path) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(tmp_path, upstream, service_max_duration=30)
    try:
        assert await adapter.health() == "ok"
        request_count = len(upstream.requests)
        document = dict(adapter.describe()[0])
        assert len(upstream.requests) == request_count
        assert document["input_schema"]["properties"]["duration"]["maximum"] == 3.0
        snapshot = adapter.last_health
        assert snapshot is not None
        assert snapshot["status"] == "ok"
        assert snapshot["cached"] is True
        assert snapshot["revision"] == MODEL_REVISION
        assert snapshot["max_duration"] == 3.0
        assert snapshot["model"] == "medium"
        assert snapshot["repo"] == MODEL_REPO
    finally:
        await adapter.aclose()


async def test_describe_uses_the_configured_limit_before_health(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, service_max_duration=5)
    try:
        document = dict(adapter.describe()[0])
        assert document["input_schema"]["properties"]["duration"]["maximum"] == 5.0
        assert adapter.last_health is None
        assert upstream.requests == []
    finally:
        await adapter.aclose()


async def test_describe_uses_the_smallest_configured_and_observed_limit(
    tmp_path,
) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 30
    adapter = make_adapter(tmp_path, upstream, service_max_duration=5)
    try:
        assert await adapter.health() == "ok"
        document = dict(adapter.describe()[0])
        assert document["input_schema"]["properties"]["duration"]["maximum"] == 5.0
    finally:
        await adapter.aclose()


async def test_describe_never_advertises_more_than_the_public_cap(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, service_max_duration=120)
    try:
        document = dict(adapter.describe()[0])
        assert document["input_schema"]["properties"]["duration"]["maximum"] == 30.0
    finally:
        await adapter.aclose()


async def test_availability_is_configured_and_health_is_separate(tmp_path) -> None:
    upstream = Upstream()
    upstream.models = []
    adapter = make_adapter(
        tmp_path,
        upstream,
        availability="ready",
        peak_vram_mib=5120,
    )
    try:
        assert await adapter.health() == "degraded"
        document = dict(adapter.describe()[0])
        # Availability is the operator qualification; Core downgrades it from
        # the last_health snapshot instead of describe performing I/O.
        assert document["availability"] == "ready"
        assert adapter.last_health is not None
        assert adapter.last_health["status"] == "degraded"
    finally:
        await adapter.aclose()


async def test_load_fails_closed_when_the_catalogue_is_empty(tmp_path) -> None:
    upstream = Upstream()
    upstream.models = []
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert not any(
        request.url.path == "/models/load" for request in upstream.requests
    )


async def test_load_fails_closed_when_the_model_is_not_cached(tmp_path) -> None:
    upstream = Upstream()
    upstream.models[0]["cached"] = False
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert not any(
        request.url.path == "/models/load" for request in upstream.requests
    )


async def test_load_fails_closed_on_a_revision_mismatch(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream, model_revision="another-revision")
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await adapter.load(plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "MODEL_UNAVAILABLE"
    assert not any(
        request.url.path == "/models/load" for request in upstream.requests
    )


async def test_runtime_binding_exposes_the_dedicated_ownership(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(
        tmp_path,
        upstream,
        unit="creation-stable-audio.service",
        device_uuid="GPU-11111111-2222-3333-4444-555555555555",
    )
    try:
        assert adapter.backend_id == "stable-audio"
        assert adapter.unit == "creation-stable-audio.service"
        assert adapter.device_uuid == "GPU-11111111-2222-3333-4444-555555555555"
        assert adapter.base_url == "http://127.0.0.1:8321"
        assert adapter.runtime_binding() == {
            "backend_id": "stable-audio",
            "unit": "creation-stable-audio.service",
            "device_uuid": "GPU-11111111-2222-3333-4444-555555555555",
            "base_url": "http://127.0.0.1:8321",
        }
    finally:
        await adapter.aclose()


# -- CS-13: media validation ------------------------------------------------


async def test_the_embedded_ogg_fixture_is_real_audio(tmp_path) -> None:
    data = ogg_vorbis_fixture()
    pages = parse_ogg(data)
    assert len(pages) >= 2
    assert pages[0]["header_type"] & 0x02
    assert pages[-1]["header_type"] & 0x04
    assert pages[0]["body"].startswith(b"\x01vorbis")
    assert [page["sequence"] for page in pages] == list(range(len(pages)))
    assert len({page["serial"] for page in pages}) == 1


async def test_a_27_byte_ogg_stub_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.ogg_override = (
        b"OggS"
        + b"\x00\x02"
        + b"\x00" * 8
        + b"\x00" * 4
        + b"\x00" * 4
        + b"\x00" * 4
        + b"\x00"
    )
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"
    assert not (plan.staging / "audio.wav").exists()
    assert not (plan.staging / "audio.ogg").exists()


async def test_a_truncated_ogg_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.ogg_override = upstream.ogg[:-10]
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_an_ogg_with_a_bad_crc_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    corrupted = bytearray(upstream.ogg)
    corrupted[-1] ^= 0xFF
    upstream.ogg_override = bytes(corrupted)
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_an_ogg_without_an_eos_page_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    pages = _ogg_pages(upstream.ogg)
    upstream.ogg_override = b"".join(pages[:-1])
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_truncated_wav_data_chunk_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.wav_override = upstream.wav[:-10]
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_wav_with_an_oversized_data_chunk_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    corrupted = bytearray(upstream.wav)
    struct.pack_into("<I", corrupted, 40, len(corrupted))
    upstream.wav_override = bytes(corrupted)
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_wav_that_is_not_pcm16_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    corrupted = bytearray(upstream.wav)
    struct.pack_into("<H", corrupted, 34, 8)
    upstream.wav_override = bytes(corrupted)
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_wav_with_a_bad_riff_size_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    corrupted = bytearray(upstream.wav)
    struct.pack_into("<I", corrupted, 4, 0)
    upstream.wav_override = bytes(corrupted)
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_missing_ogg_artifact_entry_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_include_ogg = False
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_metadata_digest_mismatch_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_override = {
        "job_id": "job-1",
        "artifacts": [
            {
                "format": "wav",
                "bytes": len(upstream.wav),
                "sha256": "0" * 64,
            }
        ],
    }
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_metadata_format_mismatch_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_override = {
        "job_id": "job-1",
        "wav": {
            "format": "ogg",
            "bytes": len(upstream.wav),
            "sha256": hashlib.sha256(upstream.wav).hexdigest(),
        },
    }
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_metadata_media_type_mismatch_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.metadata_override = {
        "job_id": "job-1",
        "artifacts": [
            {
                "format": "wav",
                "bytes": len(upstream.wav),
                "sha256": hashlib.sha256(upstream.wav).hexdigest(),
                "media_type": "image/png",
            }
        ],
    }
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_a_download_content_type_mismatch_is_rejected(tmp_path) -> None:
    upstream = Upstream()
    upstream.wav_content_type = "text/html"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "ARTIFACT_INVALID"


async def test_valid_wav_and_ogg_are_parsed_before_writing(tmp_path) -> None:
    upstream = Upstream()
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        result, _ = await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    wav_info = parse_wav((plan.staging / "audio.wav").read_bytes())
    assert wav_info == {
        "channels": 1,
        "sample_width": 2,
        "rate": 8000,
        "frames": 4000,
        "duration": 0.5,
    }
    pages = parse_ogg((plan.staging / "audio.ogg").read_bytes())
    assert pages[0]["header_type"] & 0x02
    assert pages[-1]["header_type"] & 0x04
    assert [item.relative_path for item in result.artifacts] == [
        "audio.wav",
        "audio.ogg",
    ]


# -- CS-13: error codes -----------------------------------------------------


async def test_a_run_timeout_maps_to_timeout(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_states = ["running"] * 100
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path, timeout_seconds=0)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "TIMEOUT"


async def test_a_poll_conflict_maps_to_upstream_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.job_status = 409
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"


async def test_an_interrupted_job_keeps_the_public_code_and_a_sanitised_message(
    tmp_path,
) -> None:
    upstream = Upstream()
    upstream.job_states = ["interrupted"]
    upstream.failure_code = "interrupted"
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"
    assert caught.value.public_message == "The upstream job was interrupted"


async def test_a_422_from_generate_maps_to_upstream_error(tmp_path) -> None:
    upstream = Upstream()
    upstream.generate_status = 422
    adapter = make_adapter(tmp_path, upstream)
    plan = stable_plan(tmp_path)
    try:
        with pytest.raises(RuntimeFault) as caught:
            await run_plan(adapter, plan)
    finally:
        await adapter.aclose()
    assert caught.value.code == "UPSTREAM_ERROR"
    assert len(upstream.generate_requests) == 1


def test_adapter_error_codes_are_public_contract_values() -> None:
    document = json.loads(
        (REPO_ROOT / "contracts" / "schemas" / "types.json").read_text(
            encoding="utf-8"
        )
    )
    public = set(document["$defs"]["ErrorCode"]["enum"])
    used = {
        "ARTIFACT_INVALID",
        "CLEANUP_UNVERIFIED",
        "INVALID_INPUT",
        "MODEL_UNAVAILABLE",
        "TIMEOUT",
        "UPSTREAM_ERROR",
        "UPSTREAM_UNKNOWN",
    }
    assert used <= public
    # CANCELLED is an internal dispatcher signal (it finishes the job as
    # CANCELLED without persisting a public ErrorCode), so it is deliberately
    # absent from the public enum.
    assert "CANCELLED" not in public
    # CS-21: the contract has no "interrupted" code; the adapter uses
    # UPSTREAM_ERROR and carries the distinction in the sanitised message.
    assert "interrupted" not in public


def test_openapi_fixture_documents_the_adapter_paths() -> None:
    from openapi_spec_validator import validate as validate_openapi

    document = yaml.safe_load(
        (REPO_ROOT / "ops" / "stable-audio" / "openapi.fixture.yaml").read_text(
            encoding="utf-8"
        )
    )
    validate_openapi(document)
    expected = {
        "/health",
        "/models",
        "/models/load",
        "/models/unload",
        "/audio/generate",
        "/jobs/{job_id}",
        "/jobs/{job_id}/cancel",
        "/artifacts/{job_id}/metadata",
        "/artifacts/{job_id}",
    }
    assert expected <= set(document["paths"])
