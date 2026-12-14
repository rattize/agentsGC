"""Runtime boundary (mirror of ``contracts/interfaces/runtime.pyi``).

Runtime owns worker processes, GPU ownership and recovery.  Core owns the
durable job rows.  Neither side may reach into the other's storage.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

Lane = Literal["cpu", "gpu", "remote"]
WaitReason = Literal["gpu_offline", "gpu_external", "gpu_thermal", "gpu_quarantined", "gpu_memory"]
Phase = Literal["LOADING", "RUNNING"]


@dataclass(frozen=True)
class Plan:
    job_id: str
    fence: str
    backend_id: str
    model_id: str
    model_version: str
    reuse_key: str
    lane: Lane
    peak_vram_mib: int | None
    timeout_seconds: int
    parameters: Mapping[str, object]
    inputs: Mapping[str, Path]
    staging: Path


@dataclass(frozen=True)
class Progress:
    phase: Phase
    stage: str
    percent: float | None


Emit = Callable[[Progress], Awaitable[None]]


@dataclass(frozen=True)
class ArtifactCandidate:
    relative_path: str
    role: Literal["source", "derived", "preview"]
    format: str
    media_type: str
    preview_kind: str | None
    parent_paths: tuple[str, ...]
    metadata: Mapping[str, object]


@dataclass(frozen=True)
class Result:
    artifacts: Sequence[ArtifactCandidate]
    actual_model_revision: str | None
    seed: int | None
    effective_parameters: Mapping[str, object]


class RuntimeFault(Exception):
    """A failure that Core must translate into a public job error.

    ``code`` is one of the public ``ErrorCode`` values.  ``public_message`` is
    already sanitised for clients and logs.
    """

    code: str
    public_message: str

    def __init__(self, code: str, public_message: str) -> None:
        super().__init__(public_message)
        self.code = code
        self.public_message = public_message

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.public_message}"


class Runtime(Protocol):
    async def start(self) -> None: ...

    async def status(self) -> Mapping[str, object]: ...

    async def admit(self, plan: Plan) -> WaitReason | None: ...

    async def execute(self, plan: Plan, emit: Emit) -> Result: ...

    async def cancel(self, fence: str) -> None: ...

    async def finish(self, fence: str, keep_warm: bool) -> None: ...

    async def close(self) -> None: ...
