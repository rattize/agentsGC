"""Self-contained fixtures for the re-audit regressions (R01–R10).

The recheck findings live below the HTTP surface (Runtime admission, unit
ownership, storage capacity), so the regressions drive the *real* application:
``create_app`` with its ASGI lifespan, the real ``RuntimeService``, the real
``StableAudioAdapter`` and the real ``ObjectStore``.  Only the external world is
faked: a dedicated systemd unit, NVML, and the upstream Stable Audio HTTP
service.  Nothing here imports another role's test package, and no test reaches
CUDA, systemd, a model weight or the network.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
import threading
import time
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from tests.integration.support import GPU_IMAGE_MODELS, base_config, write_config

# -- managed Stable Audio fixture -----------------------------------------
AUDIO_MODEL = "stable-audio"
AUDIO_UNIT = "creation-audio-fixture.service"
AUDIO_DEVICE = "GPU-0000-fixture"
AUDIO_ENDPOINT = "http://127.0.0.1:9"
AUDIO_TOKEN = "fixture-stable-audio-token-0000000000000001"
AUDIO_REPO = "stabilityai/stable-audio-3-medium"
AUDIO_REVISION = "rev-fixture-0001"

# -- GPU worker fixture ----------------------------------------------------
GPU_UNIT = "creation-gpu-worker"

#: Fast verification so a quarantined stop does not sleep for the production
#: recovery window.
FAST_GRACE = {"recovery_grace_seconds": 0.04, "sample_interval_seconds": 0.05}


class AudioUpstream:
    """Minimal stateful fake of the Stable Audio HTTP contract.

    Every request is recorded so a test can assert the qualification order and
    that no request was made at all.  The transport is only reachable while the
    fake dedicated unit is active: a stopped unit is a genuine cold state.
    """

    def __init__(self, *, token: str = AUDIO_TOKEN, max_duration: float = 3.0) -> None:
        self.token = token
        self.max_duration = max_duration
        self.cuda = True
        #: T03/T04 controls: an explicit upstream failure of one endpoint.  The
        #: qualification (health + catalogue) still succeeds, so the adapter has
        #: observed the real capability before the failure is injected.
        self.fail_generate = False
        self.fail_load = False
        self.requests: list[httpx.Request] = []
        self.job_states = ["queued", "running", "succeeded"]
        self.job_index = 0
        self.wav = fixtures.wav_tone()
        self.models: list[dict[str, Any]] = [
            {
                "name": "medium",
                "repo": AUDIO_REPO,
                "revision": AUDIO_REVISION,
                "cached": True,
                "loaded": False,
            }
        ]

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "unauthorized"})
        path = request.url.path

        if path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "cuda_available": self.cuda,
                    "default_model": "medium",
                    "model_loaded": False,
                    "service_max_duration": self.max_duration,
                },
            )
        if path == "/models":
            return httpx.Response(200, json={"models": self.models})
        if path == "/models/load":
            if self.fail_load:
                return httpx.Response(500, json={"detail": "load failed"})
            return httpx.Response(
                200,
                json={"model": "medium", "loaded": True, "revision": AUDIO_REVISION},
            )
        if path == "/models/unload":
            return httpx.Response(409, json={"detail": "not loaded"})
        if path == "/audio/generate":
            if self.fail_generate:
                return httpx.Response(500, json={"detail": "generation failed"})
            return httpx.Response(
                202,
                json={
                    "job_id": "job-1",
                    "state": "queued",
                    "stage": "queued",
                    "revision": AUDIO_REVISION,
                },
            )
        if path == "/jobs/job-1":
            state = self.job_states[min(self.job_index, len(self.job_states) - 1)]
            self.job_index += 1
            return httpx.Response(
                200,
                json={
                    "job_id": "job-1",
                    "state": state,
                    "stage": "completed" if state == "succeeded" else "inference",
                    "completed_steps": 8 if state == "succeeded" else 1,
                    "total_steps": 8,
                    "seed": 4242,
                    "revision": AUDIO_REVISION,
                },
            )
        if path == "/artifacts/job-1/metadata":
            return httpx.Response(
                200,
                json={
                    "job_id": "job-1",
                    "seed": 4242,
                    "revision": AUDIO_REVISION,
                    "artifacts": [
                        {
                            "format": "wav",
                            "bytes": len(self.wav),
                            "sha256": hashlib.sha256(self.wav).hexdigest(),
                        }
                    ],
                },
            )
        if path == "/artifacts/job-1":
            if request.url.params.get("format") != "wav":
                return httpx.Response(404)
            return httpx.Response(
                200, content=self.wav, headers={"content-type": "audio/wav"}
            )
        return httpx.Response(404, json={"detail": "not found"})


@dataclass
class AudioStack:
    api: TestClient
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    upstream: AudioUpstream
    adapter: Any
    refusals: dict[str, Any]


def _audio_config(
    tmp_path: Path,
    *,
    token: str | None,
    binding: Mapping[str, str] | None,
    idle_seconds: float,
    readiness_seconds: float | None = None,
    endpoint: str = AUDIO_ENDPOINT,
) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    token_file = tmp_path / "stable-audio.token"
    if token is not None:
        token_file.write_text(token, encoding="utf-8")
        token_file.chmod(0o600)
    runtime_config: dict[str, Any] = {
        "lock_path": str(tmp_path / "gpu.lock"),
        "device_uuid": AUDIO_DEVICE,
        "idle_seconds": idle_seconds,
        "units": {AUDIO_MODEL: (binding or {}).get("unit", AUDIO_UNIT)},
        "backends": {
            AUDIO_MODEL: {
                "unit": AUDIO_UNIT,
                "device_uuid": AUDIO_DEVICE,
                "endpoint": endpoint,
            }
        },
        **FAST_GRACE,
    }
    runtime_config["backends"][AUDIO_MODEL].update(dict(binding or {}))
    config = base_config(runtime=runtime_config)
    backend = {
        "type": "http",
        "enabled": True,
        "availability": "ready",
        "installation": "installed",
        "base_url": endpoint,
        "unit": AUDIO_UNIT,
        "device_uuid": AUDIO_DEVICE,
        "token_file": str(token_file),
        "model_repo": AUDIO_REPO,
        "model_revision": AUDIO_REVISION,
        "peak_vram_mib": 1024,
        "poll_interval_seconds": 0.001,
    }
    if readiness_seconds is not None:
        backend["readiness_seconds"] = readiness_seconds
    config["profiles"]["mock"]["backends"][AUDIO_MODEL] = backend
    return config


@contextmanager
def audio_stack(
    tmp_path: Path,
    *,
    token: str | None = AUDIO_TOKEN,
    binding: Mapping[str, str] | None = None,
    idle_seconds: float = 0,
    readiness_seconds: float | None = None,
    service_token: str | None = None,
    endpoint: str = AUDIO_ENDPOINT,
) -> Iterator[AudioStack]:
    """Real app + runtime + Stable Audio adapter, fake unit and upstream.

    ``service_token`` lets the fake upstream expect a different credential than
    the adapter holds (an explicit 401), ``readiness_seconds`` configures the
    bounded listener window and ``endpoint`` can be a non-loopback URL for the
    ownership preflight cases.
    """

    config = _audio_config(
        tmp_path,
        token=token,
        binding=binding,
        idle_seconds=idle_seconds,
        readiness_seconds=readiness_seconds,
        endpoint=endpoint,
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
    upstream = AudioUpstream(token=service_token or AUDIO_TOKEN)
    refusals: dict[str, Any] = {
        "armed": False,
        "remaining": 0,
        "attempted": threading.Event(),
    }

    def transport(request: httpx.Request) -> httpx.Response:
        if not unit.is_active():
            raise httpx.ConnectError("fixture unit is stopped", request=request)
        if (
            refusals["armed"]
            and refusals["remaining"] > 0
            and request.url.path == "/health"
        ):
            refusals["remaining"] -= 1
            refusals["attempted"].set()
            raise httpx.ConnectError("fixture listener is still starting", request=request)
        return upstream(request)

    adapter._client = httpx.AsyncClient(
        base_url=endpoint,
        transport=httpx.MockTransport(transport),
        trust_env=False,
    )
    try:
        with TestClient(app) as api:
            yield AudioStack(
                api=api,
                container=container,
                runtime=runtime,
                unit=unit,
                upstream=upstream,
                adapter=adapter,
                refusals=refusals,
            )
    finally:
        asyncio.run(adapter.aclose())


@dataclass
class AudioServer:
    base_url: str
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    upstream: AudioUpstream
    adapter: Any


@contextmanager
def audio_http_server(
    tmp_path: Path,
    *,
    readiness_seconds: float = 1.0,
) -> Iterator[AudioServer]:
    """A real uvicorn API with the managed audio fixture over loopback.

    Used by the stdio MCP end-to-end test, which needs a real HTTP origin.  The
    dedicated unit and the upstream service are the same fakes as
    :func:`audio_stack`; no socket leaves loopback.
    """

    import uvicorn

    config = _audio_config(
        tmp_path,
        token=AUDIO_TOKEN,
        binding=None,
        idle_seconds=0,
        readiness_seconds=readiness_seconds,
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
    upstream = AudioUpstream()

    def transport(request: httpx.Request) -> httpx.Response:
        if not unit.is_active():
            raise httpx.ConnectError("fixture unit is stopped", request=request)
        return upstream(request)

    adapter._client = httpx.AsyncClient(
        base_url=AUDIO_ENDPOINT,
        transport=httpx.MockTransport(transport),
        trust_env=False,
    )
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
    assert server.started, "the managed audio API did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield AudioServer(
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


@dataclass
class GpuStack:
    api: TestClient
    container: Any
    runtime: RuntimeService
    unit: FakeUnitController
    observer: FakeGpuObserver
    adapter: Any


@contextmanager
def gpu_stack(
    tmp_path: Path,
    *,
    observer: FakeGpuObserver | None = None,
    unit: FakeUnitController | None = None,
    idle_seconds: float = 0,
    limits: Mapping[str, int] | None = None,
    models: Sequence[Mapping[str, Any]] | None = None,
    external_compute_policy: str | None = None,
) -> Iterator[GpuStack]:
    """Real app + runtime with an observable GPU lane and a fake unit."""

    runtime_config: dict[str, Any] = {"idle_seconds": idle_seconds, **FAST_GRACE}
    if external_compute_policy is not None:
        runtime_config["external_compute_policy"] = external_compute_policy
    config = base_config(
        models=models if models is not None else GPU_IMAGE_MODELS,
        limits=limits,
        runtime=runtime_config,
    )
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    observer = observer or FakeGpuObserver(
        total_mib=24576, free_mib=24000, temperature_c=50
    )
    unit = unit or FakeUnitController(GPU_UNIT)
    runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        observer=observer,
        units={GPU_UNIT: unit},
        auto_monitor=False,
    )
    container.runtime = runtime
    with TestClient(app) as api:
        yield GpuStack(
            api=api,
            container=container,
            runtime=runtime,
            unit=unit,
            observer=observer,
            adapter=container.adapters["mock"],
        )


def count_adapter_calls(adapter: Any) -> dict[str, int]:
    """Record real adapter ``load``/``run`` calls without replacing the adapter."""

    counts = {"load": 0, "run": 0}
    original_load = adapter.load
    original_run = adapter.run

    async def load(plan):  # noqa: ANN001 - contract type
        counts["load"] += 1
        return await original_load(plan)

    async def run(plan, emit):  # noqa: ANN001 - contract types
        counts["run"] += 1
        return await original_run(plan, emit)

    adapter.load = load
    adapter.run = run
    return counts


# -- PNG construction (R08) ------------------------------------------------
def png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def build_png(
    width: int,
    height: int,
    color_type: int,
    raw: bytes,
    *,
    bit_depth: int = 8,
    interlace: int = 0,
) -> bytes:
    ihdr = struct.pack(
        ">IIBBBBB", width, height, bit_depth, color_type, 0, 0, interlace
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(raw, 9))
        + png_chunk(b"IEND", b"")
    )


def png_rows(rows: list[bytes], *, filter_byte: int = 0) -> bytes:
    return b"".join(bytes([filter_byte]) + row for row in rows)
