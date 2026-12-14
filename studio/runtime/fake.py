"""Deterministic adapter used by the Runtime test suite.

It is importable from :mod:`studio.runtime` so tests do not have to duplicate
the Adapter protocol, and it is never wired into a production profile.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

from studio.contracts.adapter import LiteralHealth
from studio.contracts.runtime import ArtifactCandidate, Emit, Plan, Progress, Result


def empty_result() -> Result:
    return Result(
        artifacts=(),
        actual_model_revision=None,
        seed=None,
        effective_parameters={},
    )


def artifact(
    relative_path: str = "out.wav",
    *,
    role: str = "source",
    format: str = "wav",  # noqa: A002 - matches the contract field name
    media_type: str = "audio/wav",
) -> ArtifactCandidate:
    return ArtifactCandidate(
        relative_path=relative_path,
        role=role,  # type: ignore[arg-type]
        format=format,
        media_type=media_type,
        preview_kind=None,
        parent_paths=(),
        metadata={},
    )


class FakeAdapter:
    """Records every call; gates and errors are injectable."""

    def __init__(
        self,
        name: str = "mock",
        *,
        result: Result | None = None,
        events: list[str] | None = None,
        load_gate: asyncio.Event | None = None,
        run_gate: asyncio.Event | None = None,
    ) -> None:
        self.name = name
        self.result = result or empty_result()
        self.events = events
        self.load_gate = load_gate
        self.run_gate = run_gate
        self.load_calls: list[Plan] = []
        self.run_calls: list[Plan] = []
        self.cancel_calls: list[str] = []
        self.unload_calls = 0
        self.load_error: BaseException | None = None
        self.run_error: BaseException | None = None
        self.loaded = False
        self.active = 0
        self.max_active = 0
        self.emitted: list[Progress] = []

    def describe(self) -> tuple[Mapping[str, object], ...]:
        return ()

    async def health(self) -> LiteralHealth:
        return "ok"

    async def load(self, plan: Plan) -> None:
        self.load_calls.append(plan)
        if self.events is not None:
            self.events.append(f"adapter.load:{plan.reuse_key}")
        if self.load_gate is not None:
            await self.load_gate.wait()
        if self.load_error is not None:
            raise self.load_error
        self.loaded = True

    async def run(self, plan: Plan, emit: Emit) -> Result:
        self.run_calls.append(plan)
        if self.events is not None:
            self.events.append(f"adapter.run:{plan.job_id}")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.run_gate is not None:
                await self.run_gate.wait()
            if self.run_error is not None:
                raise self.run_error
            await emit(Progress(phase="RUNNING", stage="generating", percent=50.0))
            self.emitted.append(Progress(phase="RUNNING", stage="generating", percent=50.0))
            return self.result
        finally:
            self.active -= 1

    async def cancel(self, fence: str) -> None:
        self.cancel_calls.append(fence)
        if self.events is not None:
            self.events.append(f"adapter.cancel:{fence}")

    async def unload(self) -> None:
        self.unload_calls += 1


def fake_plan(
    *,
    job_id: str = "00000000-0000-4000-8000-000000000001",
    fence: str = "fence-0001",
    backend_id: str = "mock",
    reuse_key: str = "mock:image:1:fp32",
    lane: str = "gpu",
    peak_vram_mib: int | None = 1024,
    timeout_seconds: int = 60,
    model_id: str = "mock-image",
    model_version: str = "1",
    staging: Path | None = None,
    parameters: Mapping[str, object] | None = None,
    inputs: Mapping[str, Path] | None = None,
) -> Plan:
    return Plan(
        job_id=job_id,
        fence=fence,
        backend_id=backend_id,
        model_id=model_id,
        model_version=model_version,
        reuse_key=reuse_key,
        lane=lane,  # type: ignore[arg-type]
        peak_vram_mib=peak_vram_mib,
        timeout_seconds=timeout_seconds,
        parameters=dict(parameters or {}),
        inputs=dict(inputs or {}),
        staging=staging or Path("/tmp/creation-studio-test-staging"),
    )


__all__ = ["FakeAdapter", "artifact", "empty_result", "fake_plan"]
