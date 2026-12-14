"""Shared fakes for Core tests.

Nothing here touches the real ``studio.runtime`` or ``studio.backends``
packages: the fakes implement the frozen protocols and are injected into the
composition root by the test fixtures.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.contracts.runtime import (
    ArtifactCandidate,
    Emit,
    Plan,
    Progress,
    Result,
    RuntimeFault,
)
from studio.core import schema
from studio.core.clock import FakeClock
from studio.core.config import load_settings
from studio.core.container import Container
from studio.core.dispatch import Dispatcher

MOCK_MODELS = (
    ("mock-image", "image", "png"),
    ("mock-audio", "audio", "wav"),
    ("mock-mesh", "mesh", "glb"),
    ("mock-voxel", "voxel", "voxel-json"),
)


def mock_parameters_schema() -> dict[str, Any]:
    return schema.types_schema()["$defs"]["MockParameters"]


def model_document(
    model_id: str,
    modality: str,
    output_formats: list[str],
    *,
    backend_id: str = "mock",
    lane: str = "cpu",
    availability: str = "ready",
    peak_vram_mib: int | None = None,
    timeout_seconds: int = 60,
    mock: bool = True,
    input_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": model_id,
        "version": "1",
        "name": model_id,
        "backend_id": backend_id,
        "modality": modality,
        "installation": "installed" if availability == "ready" else "missing",
        "availability": availability,
        "mock": mock,
        "input_schema": input_schema or mock_parameters_schema(),
        "resources": {
            "lane": lane,
            "peak_vram_mib": peak_vram_mib if lane == "gpu" else None,
            "timeout_seconds": timeout_seconds,
        },
        "output_formats": output_formats,
        "license_url": None,
    }


class FakeAdapter:
    def __init__(
        self,
        *,
        lane: str = "cpu",
        models: tuple[str, ...] | None = None,
        mock: bool = True,
    ) -> None:
        self.lane = lane
        self.models = models or tuple(item[0] for item in MOCK_MODELS)
        self.mock = mock
        self.unloaded = 0

    def describe(self) -> tuple[dict[str, Any], ...]:
        documents = []
        for model_id, modality, format_name in MOCK_MODELS:
            if model_id not in self.models:
                continue
            documents.append(
                model_document(
                    model_id,
                    modality,
                    [format_name],
                    lane=self.lane,
                    peak_vram_mib=1024 if self.lane == "gpu" else None,
                    mock=self.mock,
                )
            )
        return tuple(documents)

    async def health(self) -> str:
        return "ok"

    async def load(self, plan: Plan) -> None:
        return None

    async def run(self, plan: Plan, emit: Emit) -> Result:
        raise RuntimeFault("INTERNAL", "FakeAdapter does not run jobs")

    async def cancel(self, fence: str) -> None:
        return None

    async def unload(self) -> None:
        self.unloaded += 1


@dataclass
class Script:
    wait: str | None = None
    fault: str | None = None
    hold_at: str | None = None
    artifacts: str | None = None
    delay: float = 0.0


@dataclass
class FakeRuntime:
    """Scripted ``Runtime`` implementing the frozen protocol."""

    emit_loading: bool = True
    scripts: dict[str, Script] = field(default_factory=dict)
    waits: dict[str, str] = field(default_factory=dict)
    holds: dict[str, asyncio.Event] = field(default_factory=dict)
    entered: dict[str, asyncio.Event] = field(default_factory=dict)
    paused: dict[str, asyncio.Event] = field(default_factory=dict)
    cancel_events: dict[str, asyncio.Event] = field(default_factory=dict)
    admit_calls: list[str] = field(default_factory=list)
    cancel_calls: list[str] = field(default_factory=list)
    finish_calls: list[tuple[str, bool]] = field(default_factory=list)
    executions: list[str] = field(default_factory=list)
    active: dict[str, int] = field(default_factory=dict)
    max_active: dict[str, int] = field(default_factory=dict)
    started: bool = False
    closed: bool = False
    status_document: dict[str, Any] = field(
        default_factory=lambda: {
            "state": "IDLE",
            "simulated": True,
            "device_uuid": "fake-gpu-0000",
            "total_mib": 24576,
            "free_mib": 24000,
            "temperature_c": 50,
            "external_compute_count": 0,
            "observed_at": None,
            "active_job_id": None,
            "reason": None,
        }
    )

    # -- scripting ------------------------------------------------------
    def script(self, job_id: str, **kwargs: Any) -> None:
        current = self.scripts.get(job_id) or Script()
        for key, value in kwargs.items():
            setattr(current, key, value)
        self.scripts[job_id] = current

    def hold(self, job_id: str) -> asyncio.Event:
        event = self.holds.get(job_id)
        if event is None:
            event = asyncio.Event()
            self.holds[job_id] = event
        return event

    def release(self, job_id: str) -> None:
        self.hold(job_id).set()

    def entered_event(self, job_id: str) -> asyncio.Event:
        event = self.entered.get(job_id)
        if event is None:
            event = asyncio.Event()
            self.entered[job_id] = event
        return event

    async def wait_entered(self, job_id: str, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self.entered_event(job_id).wait(), timeout=timeout)

    async def wait_paused(self, job_id: str, timeout: float = 5.0) -> None:
        event = self.paused.get(job_id)
        if event is None:
            event = asyncio.Event()
            self.paused[job_id] = event
        await asyncio.wait_for(event.wait(), timeout=timeout)

    def cancelled(self, fence: str) -> bool:
        event = self.cancel_events.get(fence)
        return event is not None and event.is_set()

    # -- Runtime protocol ----------------------------------------------
    async def start(self) -> None:
        self.started = True

    async def status(self) -> dict[str, Any]:
        return dict(self.status_document)

    async def admit(self, plan: Plan) -> str | None:
        self.admit_calls.append(plan.job_id)
        wait = self.waits.pop(plan.job_id, None)
        if wait is None:
            script = self.scripts.get(plan.job_id)
            wait = script.wait if script is not None else None
        return wait

    async def execute(self, plan: Plan, emit: Emit) -> Result:
        lane = plan.lane
        self.active[lane] = self.active.get(lane, 0) + 1
        self.max_active[lane] = max(self.max_active.get(lane, 0), self.active[lane])
        self.executions.append(plan.job_id)
        self.entered_event(plan.job_id).set()
        script = self.scripts.get(plan.job_id) or Script()
        try:
            if script.fault:
                raise RuntimeFault(script.fault, "scripted failure")
            if self.emit_loading:
                await emit(Progress(phase="LOADING", stage="loading", percent=None))
            if script.hold_at == "LOADING":
                await self._pause(plan)
            await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
            if script.hold_at == "RUNNING":
                await self._pause(plan)
            if self.cancelled(plan.fence):
                raise RuntimeFault("CANCELLED", "cancelled")
            if script.delay:
                await asyncio.sleep(script.delay)
            if self.cancelled(plan.fence):
                raise RuntimeFault("CANCELLED", "cancelled")
            artifacts = self._write_artifacts(plan, script.artifacts)
            await emit(Progress(phase="RUNNING", stage="running", percent=90.0))
            return Result(
                artifacts=artifacts,
                actual_model_revision="fake-1",
                seed=plan.parameters.get("seed"),
                effective_parameters=dict(plan.parameters),
            )
        finally:
            self.active[lane] -= 1

    async def cancel(self, fence: str) -> None:
        self.cancel_calls.append(fence)
        event = self.cancel_events.get(fence)
        if event is None:
            event = asyncio.Event()
            self.cancel_events[fence] = event
        event.set()
        for job_hold in self.holds.values():
            job_hold.set()

    async def finish(self, fence: str, keep_warm: bool) -> None:
        # Model a real asynchronous worker hand-off so the dispatcher task is
        # still pending when a test starts draining completed work.
        await asyncio.sleep(0)
        self.finish_calls.append((fence, keep_warm))

    async def close(self) -> None:
        self.closed = True

    # -- helpers --------------------------------------------------------
    async def _pause(self, plan: Plan) -> None:
        hold = self.hold(plan.job_id)
        cancel = self.cancel_events.get(plan.fence)
        if cancel is None:
            cancel = asyncio.Event()
            self.cancel_events[plan.fence] = cancel
        paused = self.paused.get(plan.job_id)
        if paused is None:
            paused = asyncio.Event()
            self.paused[plan.job_id] = paused
        paused.set()
        wait_hold = asyncio.create_task(hold.wait())
        wait_cancel = asyncio.create_task(cancel.wait())
        done, pending = await asyncio.wait(
            {wait_hold, wait_cancel}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if cancel.is_set():
            raise RuntimeFault("CANCELLED", "cancelled")

    def _write_artifacts(self, plan: Plan, kind: str | None) -> tuple[ArtifactCandidate, ...]:
        model = plan.model_id
        plan.staging.mkdir(parents=True, exist_ok=True)
        if kind == "empty":
            return ()
        if kind == "audio" or model == "mock-audio":
            (plan.staging / "out.wav").write_bytes(fixtures.wav_tone())
            (plan.staging / "waveform.png").write_bytes(
                fixtures.png_checkerboard(width=16, height=4, cell=1)
            )
            return (
                ArtifactCandidate(
                    relative_path="out.wav",
                    role="source",
                    format="wav",
                    media_type="audio/wav",
                    preview_kind=None,
                    parent_paths=(),
                    metadata={"duration_seconds": 0.25, "sample_rate": 8000, "channels": 1},
                ),
                ArtifactCandidate(
                    relative_path="waveform.png",
                    role="preview",
                    format="png",
                    media_type="image/png",
                    preview_kind="waveform",
                    parent_paths=("out.wav",),
                    metadata={"width": 16, "height": 4},
                ),
            )
        if kind == "mesh" or model == "mock-mesh":
            (plan.staging / "out.glb").write_bytes(fixtures.glb_triangle())
            return (
                ArtifactCandidate(
                    relative_path="out.glb",
                    role="source",
                    format="glb",
                    media_type="model/gltf-binary",
                    preview_kind=None,
                    parent_paths=(),
                    metadata={"primitive_count": 1, "bounds": [[0, 0, 0], [1, 1, 0]]},
                ),
            )
        if kind == "voxel" or model == "mock-voxel":
            (plan.staging / "out.json").write_bytes(fixtures.voxel_json())
            return (
                ArtifactCandidate(
                    relative_path="out.json",
                    role="source",
                    format="voxel-json",
                    media_type="application/vnd.creation-studio.voxel+json",
                    preview_kind=None,
                    parent_paths=(),
                    metadata={"dimensions": [2, 2, 2], "occupied": 1},
                ),
            )
        (plan.staging / "out.png").write_bytes(fixtures.png_checkerboard())
        (plan.staging / "preview.png").write_bytes(
            fixtures.png_checkerboard(width=16, height=4, cell=1)
        )
        return (
            ArtifactCandidate(
                relative_path="out.png",
                role="source",
                format="png",
                media_type="image/png",
                preview_kind=None,
                parent_paths=(),
                metadata={"width": 8, "height": 8},
            ),
            ArtifactCandidate(
                relative_path="preview.png",
                role="preview",
                format="png",
                media_type="image/png",
                preview_kind="image",
                parent_paths=("out.png",),
                metadata={"width": 16, "height": 4},
            ),
        )


def build_container(
    tmp_path: Path,
    *,
    runtime: FakeRuntime | None = None,
    adapter: FakeAdapter | None = None,
    clock: FakeClock | None = None,
    config: dict[str, Any] | None = None,
) -> Container:
    """Construct and start a ``Container`` with fake adapters and runtime."""
    config_path = tmp_path / "studio.yaml"
    if config is not None:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    settings = load_settings(
        config_path=config_path, profile="mock", data_dir=tmp_path / "data"
    )
    runtime = runtime or FakeRuntime()
    adapter = adapter or FakeAdapter()
    with patch("studio.core.container.build_adapters", lambda _settings: {"mock": adapter}):
        with patch("studio.core.container.build_runtime", lambda _settings, _a: runtime):
            with patch("studio.core.container.SystemClock", lambda: clock or FakeClock()):
                container = Container(settings, clock=clock or FakeClock())
    container.start()
    return container


@contextmanager
def core_app(
    tmp_path: Path,
    *,
    runtime: FakeRuntime | None = None,
    adapter: FakeAdapter | None = None,
    clock: FakeClock | None = None,
    config: dict[str, Any] | None = None,
    start_dispatcher: bool = False,
):
    """Build a real ASGI app with fake runtime/adapters (dispatcher off by default)."""
    runtime = runtime or FakeRuntime()
    adapter = adapter or FakeAdapter()
    clock = clock or FakeClock()
    config_path = tmp_path / "studio.yaml"
    if config is not None:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with ExitStack() as stack:
        stack.enter_context(
            patch("studio.core.container.build_adapters", lambda _settings: {"mock": adapter})
        )
        stack.enter_context(
            patch("studio.core.container.build_runtime", lambda _settings, _a: runtime)
        )
        stack.enter_context(patch("studio.core.container.SystemClock", lambda: clock))
        if not start_dispatcher:
            stack.enter_context(patch.object(Dispatcher, "start", lambda self: None))
        app = create_app(
            data_dir=tmp_path / "data",
            config_path=config_path,
            profile="mock",
        )
        with TestClient(app) as client:
            yield client, app.state.container


def seed_job(
    container: Container,
    *,
    project_id: str = "demo",
    principal_id: str = "bot",
    model_id: str = "mock-image",
    state: str = "QUEUED",
    lane: str = "cpu",
    accept_seq: int | None = None,
    fence: str | None = None,
    slot_id: str | None = None,
) -> str:
    """Insert a job row directly (recovery/claim tests only)."""
    import uuid
    from studio.core.clock import format_timestamp

    job_id = str(uuid.uuid4())
    now = format_timestamp(container.clock.now())
    if accept_seq is None:
        with container.db.connect() as connection:
            accept_seq = int(
                connection.execute("SELECT COALESCE(MAX(accept_seq), 0) FROM jobs").fetchone()[0]
            ) + 1
    model = container.registry.get(model_id, "1")
    assert model is not None
    with container.db.transaction() as connection:
        connection.execute(
            "INSERT INTO jobs(id, project_id, principal_id, accept_seq, model_id,"
            " model_version, model_digest, model_json, backend_id, modality, mock,"
            " lane, state, priority, priority_rank, revision, wait_reason,"
            " progress_json, error_json, parameters_json, request_json, input_count,"
            " fence, timeout_seconds, wait_deadline_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, '1', ?, ?, 'mock', ?, 1, ?, ?, 'normal', 1, 0,"
            " NULL, '{\"stage\": \"queued\", \"percent\": null}', NULL, ?, ?, 0, ?,"
            " 60, NULL, ?, ?)",
            (
                job_id,
                project_id,
                principal_id,
                accept_seq,
                model_id,
                model.digest(),
                json.dumps(model.to_public(), sort_keys=True),
                model.modality,
                lane,
                state,
                json.dumps({"prompt": "x", "seed": 1}),
                json.dumps({"prompt": "x", "seed": 1}),
                fence,
                now,
                now,
            ),
        )
        if slot_id is not None:
            connection.execute(
                "UPDATE slots SET job_id = ?, fence = ? WHERE slot_id = ?",
                (job_id, fence, slot_id),
            )
    return job_id
