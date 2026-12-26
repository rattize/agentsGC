"""Self-contained native Stable Audio integration fixtures.

These helpers drive the real ``create_app``, ``RuntimeService`` and
``StableAudioAdapter`` with ``protocol: native`` against an in-memory fake of
the unmodified pinned Stable Sound service.  Only loopback and fake units are
used: no model weights, CUDA, external network or real systemd.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.integration.support import base_config, write_config

AUDIO_MODEL = "stable-audio"
AUDIO_UNIT = "creation-audio-fixture.service"
AUDIO_DEVICE = "GPU-0000-fixture"
AUDIO_ENDPOINT = "http://127.0.0.1:9"
AUDIO_TOKEN = "fixture-stable-audio-token-0000000000000001"
AUDIO_REPO = "stabilityai/stable-audio-3-medium"
AUDIO_REVISION = "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
IMPLEMENTATION_REVISION = "4007b6f2987bcb760626c2b4ae3e3541753984e9"
JOB_ID = "11111111-1111-4111-8111-111111111111"
FAST_GRACE = {"recovery_grace_seconds": 0.04, "sample_interval_seconds": 0.05}


class NativeAudioUpstream:
    """Stateful fake of the pinned native Stable Sound HTTP API."""

    def __init__(self, *, token: str = AUDIO_TOKEN, max_duration: float = 3.0) -> None:
        self.token = token
        self.max_duration = max_duration
        self.wav = fixtures.wav_tone()
        self.requests: list[httpx.Request] = []
        self.generate_requests: list[httpx.Request] = []
        self.load_requests: list[httpx.Request] = []
        self.job_script = [
            {"status": "queued", "stage": "queued", "completed_steps": 0},
            {"status": "running", "stage": "loading", "completed_steps": 0},
            {"status": "running", "stage": "sampling", "completed_steps": 2},
            {"status": "running", "stage": "sampling", "completed_steps": 8},
            {"status": "running", "stage": "saving", "completed_steps": 8},
            {"status": "succeeded", "stage": "complete", "completed_steps": 8},
        ]
        self.job_index = 0
        self.parameters: dict[str, Any] | None = None
        self.revision = AUDIO_REVISION
        self.implementation_revision = IMPLEMENTATION_REVISION
        self.artifact_prompt_override: str | None = None
        self.job_prompt_override: str | None = None

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def artifact(self) -> dict[str, Any]:
        parameters = dict(self.parameters or {})
        if self.artifact_prompt_override is not None:
            parameters["prompt"] = self.artifact_prompt_override
        return {
            "artifact_id": JOB_ID,
            "model": "medium",
            "model_repo": AUDIO_REPO,
            "model_revision": self.revision,
            "implementation_revision": self.implementation_revision,
            "parameters": parameters,
            "duration_seconds": 0.25,
            "sample_rate": 8000,
            "channels": 1,
            "peak_amplitude": 0.5,
            "model_load_seconds": 0.1,
            "model_load_peak_allocated_mib": 100.0,
            "inference_seconds": 0.2,
            "inference_peak_allocated_mib": 100.0,
            "inference_peak_reserved_mib": 200.0,
            "files": [
                {
                    "format": "wav",
                    "path": "/etc/passwd",
                    "download_url": "http://evil.invalid/secret.wav",
                    "bytes": len(self.wav),
                }
            ],
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method
        if path == "/health" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "cuda_available": True,
                    "default_model_cached": True,
                    "loaded_model": None,
                    "service_max_duration": 99,
                },
            )
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "unauthorized"})
        if path == "/models" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "default_model": "medium",
                    "implementation_revision": self.implementation_revision,
                    "idle_unload_seconds": 60,
                    "models": [
                        {
                            "id": "medium",
                            "repo": AUDIO_REPO,
                            "revision": self.revision,
                            "use": "music, SFX, ambience",
                            "official_max_duration": 380,
                            "service_max_duration": self.max_duration,
                            "cached": True,
                            "loaded": False,
                        }
                    ],
                },
            )
        if path == "/models/load" and method == "POST":
            self.load_requests.append(request)
            return httpx.Response(404, json={"detail": "not found"})
        if path == "/models/unload" and method == "POST":
            return httpx.Response(200, json={"before": {}, "after": {}})
        if path == "/audio/generate" and method == "POST":
            self.generate_requests.append(request)
            body = json.loads(request.content)
            raw_prompt = body.get("prompt")
            if not isinstance(raw_prompt, str):
                return httpx.Response(422, json={"detail": "prompt is required"})
            # Independent fixture of the pinned GenerateRequest:
            # str_strip_whitespace=True, min_length=1, max_length=2000.
            prompt = raw_prompt.strip()
            if not prompt or len(prompt) > 2000:
                return httpx.Response(422, json={"detail": "prompt is invalid"})
            self.parameters = {
                "prompt": prompt,
                "duration": float(body.get("duration", 10)),
                "seed": body.get("seed", 4242),
                "steps": body.get("steps", 8),
                "model": body.get("model", "medium"),
                "mode": body.get("mode", "text-to-audio"),
                "input_id": None,
                "init_noise_level": None,
                "regions": None,
                "chunked_decode": None,
                "ogg": body.get("ogg", False),
            }
            return httpx.Response(
                202,
                json={
                    "job_id": JOB_ID,
                    "status": "queued",
                    "stage": "queued",
                    "completed_steps": 0,
                    "parameters": self.parameters,
                    "created_at": "2026-12-26T00:00:00Z",
                    "updated_at": "2026-12-26T00:00:00Z",
                    "error": None,
                    "artifact": None,
                },
            )
        if path == f"/jobs/{JOB_ID}" and method == "GET":
            entry = self.job_script[min(self.job_index, len(self.job_script) - 1)]
            self.job_index += 1
            status = entry["status"]
            parameters = dict(self.parameters or {})
            if self.job_prompt_override is not None:
                parameters["prompt"] = self.job_prompt_override
            document = {
                "job_id": JOB_ID,
                "status": status,
                "stage": entry["stage"],
                "completed_steps": entry["completed_steps"],
                "parameters": parameters,
                "created_at": "2026-12-26T00:00:00Z",
                "updated_at": "2026-12-26T00:00:01Z",
                "error": None,
                "artifact": self.artifact() if status == "succeeded" else None,
            }
            return httpx.Response(200, json=document)
        if path == f"/artifacts/{JOB_ID}/metadata" and method == "GET":
            return httpx.Response(200, json=self.artifact())
        if path == f"/artifacts/{JOB_ID}" and method == "GET":
            if request.url.params.get("format") != "wav":
                return httpx.Response(404)
            return httpx.Response(
                200, content=self.wav, headers={"content-type": "audio/wav"}
            )
        return httpx.Response(404, json={"detail": "not found"})


@dataclass
class NativeAudioStack:
    api: TestClient
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    upstream: NativeAudioUpstream
    adapter: Any


@dataclass
class NativeAudioServer:
    base_url: str
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    upstream: NativeAudioUpstream
    adapter: Any


def _native_config(tmp_path: Path, *, max_artifact_bytes: int | None = None) -> tuple[dict[str, Any], Path]:
    token_file = tmp_path / "stable-audio.token"
    token_file.write_text(AUDIO_TOKEN, encoding="utf-8")
    token_file.chmod(0o600)
    runtime_config: dict[str, Any] = {
        "lock_path": str(tmp_path / "gpu.lock"),
        "device_uuid": AUDIO_DEVICE,
        "idle_seconds": 0,
        "units": {AUDIO_MODEL: AUDIO_UNIT},
        "backends": {
            AUDIO_MODEL: {
                "unit": AUDIO_UNIT,
                "device_uuid": AUDIO_DEVICE,
                "endpoint": AUDIO_ENDPOINT,
            }
        },
        **FAST_GRACE,
    }
    config = base_config(runtime=runtime_config)
    config["profiles"]["mock"]["backends"][AUDIO_MODEL] = {
        "type": "http",
        "driver": "stable-audio",
        "protocol": "native",
        "enabled": True,
        "availability": "ready",
        "installation": "installed",
        "base_url": AUDIO_ENDPOINT,
        "unit": AUDIO_UNIT,
        "device_uuid": AUDIO_DEVICE,
        "token_file": str(token_file),
        "model": "medium",
        "model_repo": AUDIO_REPO,
        "model_revision": AUDIO_REVISION,
        "implementation_revision": IMPLEMENTATION_REVISION,
        "peak_vram_mib": 1024,
        "service_max_duration": 30,
        "poll_interval_seconds": 0.001,
    }
    if max_artifact_bytes is not None:
        config["profiles"]["mock"]["backends"][AUDIO_MODEL][
            "max_artifact_bytes"
        ] = max_artifact_bytes
    return config, token_file


def _build(tmp_path: Path, *, max_artifact_bytes: int | None = None):
    config, token_file = _native_config(
        tmp_path, max_artifact_bytes=max_artifact_bytes
    )
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    unit = FakeUnitController(AUDIO_UNIT, active=True)
    runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        units={AUDIO_UNIT: unit},
        auto_monitor=False,
    )
    container.runtime = runtime
    adapter = container.adapters[AUDIO_MODEL]
    asyncio.run(adapter.aclose())
    upstream = NativeAudioUpstream()

    def transport(request: httpx.Request) -> httpx.Response:
        if not unit.is_active():
            raise httpx.ConnectError("fixture unit is stopped", request=request)
        return upstream(request)

    adapter._client = httpx.AsyncClient(
        base_url=AUDIO_ENDPOINT,
        transport=httpx.MockTransport(transport),
        trust_env=False,
    )
    return app, container, runtime, unit, upstream, adapter, token_file


@contextmanager
def native_audio_stack(
    tmp_path: Path, *, max_artifact_bytes: int | None = None
) -> Iterator[NativeAudioStack]:
    app, container, runtime, unit, upstream, adapter, _ = _build(
        tmp_path, max_artifact_bytes=max_artifact_bytes
    )
    try:
        with TestClient(app) as api:
            yield NativeAudioStack(
                api=api,
                container=container,
                runtime=runtime,
                unit=unit,
                upstream=upstream,
                adapter=adapter,
            )
    finally:
        asyncio.run(adapter.aclose())


@contextmanager
def native_audio_http_server(tmp_path: Path) -> Iterator[NativeAudioServer]:
    import uvicorn

    app, container, runtime, unit, upstream, adapter, _ = _build(tmp_path)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "the native audio API did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield NativeAudioServer(
            base_url=f"http://127.0.0.1:{port}",
            container=container,
            runtime=runtime,
            unit=unit,
            upstream=upstream,
            adapter=adapter,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        asyncio.run(adapter.aclose())
