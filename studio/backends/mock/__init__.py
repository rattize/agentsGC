"""Deterministic mock adapters.

The mock backend is the default development path.  It exercises the full
adapter protocol (describe/health/load/run/cancel/unload) without CUDA, model
weights, the network or external services.  Media bytes depend only on
``sha256(prompt + seed)``; job ids and clocks are used for staging and
bookkeeping but never for the encoded files.
"""

from __future__ import annotations

import asyncio
import io
import json
import struct
import wave
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from studio.backends.media import (
    glb_triangle,
    media_type_for_format,
    png_checkerboard,
    png_waveform,
    seed_digest,
    synth_samples,
    voxel_document,
    voxel_json,
    wav_bytes,
)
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

__all__ = ["MockAdapter"]

_MODEL_SPECS: dict[str, dict[str, str]] = {
    "mock-image": {
        "name": "Mock Image",
        "modality": "image",
        "format": "png",
    },
    "mock-audio": {
        "name": "Mock Audio",
        "modality": "audio",
        "format": "wav",
    },
    "mock-mesh": {
        "name": "Mock Mesh",
        "modality": "mesh",
        "format": "glb",
    },
    "mock-voxel": {
        "name": "Mock Voxel",
        "modality": "voxel",
        "format": "voxel-json",
    },
}

_DEFAULT_TIMEOUT_SECONDS = 120
_DEFAULT_GPU_PEAK_MIB = 1024
_MAX_SEED = 4294967295
_SIMULATIONS = frozenset({"ok", "failure", "crash", "oom", "stall"})


def _cancelled_fault() -> RuntimeFault:
    return RuntimeFault("CANCELLED", "The job was cancelled")


def _png_metadata(data: bytes) -> dict[str, object]:
    width, height, depth, color = struct.unpack(">IIBB", data[16:26])
    return {
        "width": width,
        "height": height,
        "bit_depth": depth,
        "color_type": color,
    }


def _wav_metadata(data: bytes, samples: list[int]) -> dict[str, object]:
    with wave.open(io.BytesIO(data), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate()
        channels = handle.getnchannels()
        sample_width = handle.getsampwidth()
    peak = max((abs(sample) for sample in samples), default=0)
    return {
        "sample_rate": rate,
        "channels": channels,
        "sample_width": sample_width,
        "frames": frames,
        "duration_seconds": frames / rate if rate else 0.0,
        "peak": peak,
    }


def _glb_metadata(data: bytes) -> dict[str, object]:
    json_length = struct.unpack("<I", data[12:16])[0]
    document = json.loads(data[20 : 20 + json_length])
    binary_length = struct.unpack("<I", data[20 + json_length : 24 + json_length])[0]
    primitives = sum(
        len(mesh.get("primitives", [])) for mesh in document.get("meshes", [])
    )
    accessors = document.get("accessors", [])
    vertices = int(accessors[0]["count"]) if accessors else 0
    return {
        "primitive_count": primitives,
        "vertex_count": vertices,
        "triangle_count": vertices // 3 if vertices else 0,
        "buffer_bytes": binary_length,
    }


@dataclass(frozen=True)
class _ModelDeclaration:
    model_id: str
    overrides: Mapping[str, object]


class MockAdapter:
    """One mock backend serving the deterministic fixture models."""

    def __init__(self, backend_id: str, settings: Mapping[str, object]) -> None:
        self._backend_id = backend_id
        self._settings = dict(settings)
        self._enabled = bool(settings.get("enabled", True))
        self._declarations = self._parse_models(settings.get("models"))
        self._documents = tuple(self._document(item) for item in self._declarations)
        self._declared_ids = frozenset(item.model_id for item in self._declarations)
        self._cancelled: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._loaded: set[str] = set()
        self._load_counts: dict[str, int] = {}

    # -- catalogue ------------------------------------------------------
    @staticmethod
    def _parse_models(raw: object) -> tuple[_ModelDeclaration, ...]:
        # The operator declares the models a backend serves.  An implicit
        # ``{type: mock}`` block therefore advertises nothing, which keeps the
        # wave 0 catalogue behaviour (unknown model -> 404) intact.
        if not isinstance(raw, (list, tuple)):
            return ()
        declarations: list[_ModelDeclaration] = []
        seen: set[str] = set()
        for item in raw:
            if isinstance(item, str):
                model_id = item
                overrides: Mapping[str, object] = {}
            elif isinstance(item, Mapping):
                candidate = item.get("id")
                if not isinstance(candidate, str):
                    continue
                model_id = candidate
                overrides = dict(item)
            else:
                continue
            if model_id in seen or model_id not in _MODEL_SPECS:
                continue
            seen.add(model_id)
            declarations.append(_ModelDeclaration(model_id, overrides))
        return tuple(declarations)

    def _document(self, declaration: _ModelDeclaration) -> dict[str, object]:
        spec = _MODEL_SPECS[declaration.model_id]
        overrides = declaration.overrides
        lane = overrides.get("lane", self._settings.get("lane", "cpu"))
        if lane not in ("cpu", "gpu"):
            lane = "cpu"
        peak_vram_mib: int | None = None
        if lane == "gpu":
            candidate = overrides.get(
                "peak_vram_mib",
                self._settings.get("peak_vram_mib", _DEFAULT_GPU_PEAK_MIB),
            )
            if (
                isinstance(candidate, int)
                and not isinstance(candidate, bool)
                and candidate >= 1
            ):
                peak_vram_mib = candidate
            else:
                peak_vram_mib = _DEFAULT_GPU_PEAK_MIB
        timeout_seconds = overrides.get(
            "timeout_seconds",
            self._settings.get("timeout_seconds", _DEFAULT_TIMEOUT_SECONDS),
        )
        if (
            not isinstance(timeout_seconds, int)
            or isinstance(timeout_seconds, bool)
            or timeout_seconds < 1
        ):
            timeout_seconds = _DEFAULT_TIMEOUT_SECONDS
        name = overrides.get("name", spec["name"])
        if not isinstance(name, str) or not name:
            name = spec["name"]
        return {
            "id": declaration.model_id,
            "version": "1",
            "name": name,
            "backend_id": self._backend_id,
            "modality": spec["modality"],
            "installation": "installed",
            "availability": "ready" if self._enabled else "disabled",
            "mock": True,
            "input_schema": parameter_schema("MockParameters"),
            "resources": {
                "lane": lane,
                "peak_vram_mib": peak_vram_mib,
                "timeout_seconds": timeout_seconds,
            },
            "output_formats": [spec["format"]],
            "license_url": None,
        }

    def describe(self) -> tuple[Mapping[str, object], ...]:
        return tuple(deepcopy(dict(document)) for document in self._documents)

    async def health(self) -> LiteralHealth:
        return "ok" if self._enabled else "offline"

    # -- lifecycle ------------------------------------------------------
    async def load(self, plan: Plan) -> None:
        self._require_enabled()
        if plan.reuse_key in self._loaded:
            return
        self._loaded.add(plan.reuse_key)
        self._load_counts[plan.reuse_key] = self._load_counts.get(plan.reuse_key, 0) + 1

    def _require_enabled(self) -> None:
        if not self._enabled:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The mock backend is disabled")

    async def unload(self) -> None:
        self._loaded.clear()

    @property
    def load_counts(self) -> Mapping[str, int]:
        return dict(self._load_counts)

    @property
    def loaded_keys(self) -> frozenset[str]:
        return frozenset(self._loaded)

    async def cancel(self, fence: str) -> None:
        self._cancelled.add(fence)
        event = self._cancel_events.get(fence)
        if event is not None:
            event.set()

    # -- execution ------------------------------------------------------
    def _check_cancelled(self, fence: str) -> None:
        if fence in self._cancelled:
            raise _cancelled_fault()

    async def _wait_until_cancelled(self, fence: str) -> None:
        event = self._cancel_events.setdefault(fence, asyncio.Event())
        self._check_cancelled(fence)
        await event.wait()
        raise _cancelled_fault()

    def _parameters(self, plan: Plan) -> tuple[str, int, str]:
        prompt = plan.parameters.get("prompt")
        if not isinstance(prompt, str) or not prompt or len(prompt) > 2000:
            raise RuntimeFault("INVALID_INPUT", "prompt must be a non-empty string")
        seed = plan.parameters.get("seed", 0)
        if (
            not isinstance(seed, int)
            or isinstance(seed, bool)
            or not 0 <= seed <= _MAX_SEED
        ):
            raise RuntimeFault("INVALID_INPUT", "seed must be an unsigned 32-bit integer")
        simulate = plan.parameters.get("simulate", "ok")
        if simulate not in _SIMULATIONS:
            raise RuntimeFault("INVALID_INPUT", "simulate must be a supported mode")
        return prompt, seed, str(simulate)

    async def run(self, plan: Plan, emit: Emit) -> Result:
        self._require_enabled()
        self._check_cancelled(plan.fence)
        if plan.model_id not in self._declared_ids:
            raise RuntimeFault("MODEL_UNAVAILABLE", "The requested model is not served")
        prompt, seed, simulate = self._parameters(plan)

        digest = seed_digest(prompt, seed)

        await emit(Progress("RUNNING", "generate", 10.0))
        await asyncio.sleep(0)
        self._check_cancelled(plan.fence)

        await emit(Progress("RUNNING", "encode", 55.0))
        await asyncio.sleep(0)
        self._check_cancelled(plan.fence)

        if simulate == "failure":
            raise RuntimeFault("UPSTREAM_ERROR", "The mock backend reported a failure")
        if simulate == "crash":
            raise RuntimeFault("WORKER_CRASH", "The mock worker crashed")
        if simulate == "oom":
            raise RuntimeFault("GPU_OOM", "The mock worker ran out of GPU memory")
        if simulate == "stall":
            await self._wait_until_cancelled(plan.fence)

        artifacts = self._render(plan.model_id, digest, plan.staging)
        self._check_cancelled(plan.fence)

        await emit(Progress("RUNNING", "finalize", 90.0))
        self._check_cancelled(plan.fence)

        return Result(
            artifacts=artifacts,
            actual_model_revision="mock-1",
            seed=seed,
            effective_parameters={
                "prompt": prompt,
                "seed": seed,
                "simulate": simulate,
            },
        )

    # -- media ----------------------------------------------------------
    @staticmethod
    def _artifact(
        staging: Path,
        relative_path: str,
        data: bytes,
        *,
        role: Literal["source", "derived", "preview"],
        format_name: str,
        preview_kind: str | None,
        parent_paths: tuple[str, ...],
        extra: Mapping[str, object] | None = None,
    ) -> ArtifactCandidate:
        write_artifact(staging, relative_path, data)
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
            preview_kind=preview_kind,
            parent_paths=parent_paths,
            metadata=metadata,
        )

    def _render(
        self, model_id: str, digest: bytes, staging: Path
    ) -> tuple[ArtifactCandidate, ...]:
        if model_id == "mock-image":
            image = png_checkerboard(digest)
            preview = png_checkerboard(digest, width=8, height=8, cell=2)
            return (
                self._artifact(
                    staging,
                    "image.png",
                    image,
                    role="source",
                    format_name="png",
                    preview_kind=None,
                    parent_paths=(),
                    extra=_png_metadata(image),
                ),
                self._artifact(
                    staging,
                    "image.preview.png",
                    preview,
                    role="preview",
                    format_name="png",
                    preview_kind="image",
                    parent_paths=("image.png",),
                    extra=_png_metadata(preview),
                ),
            )
        if model_id == "mock-audio":
            samples = synth_samples(digest)
            audio = wav_bytes(samples)
            waveform = png_waveform(samples)
            return (
                self._artifact(
                    staging,
                    "audio.wav",
                    audio,
                    role="source",
                    format_name="wav",
                    preview_kind=None,
                    parent_paths=(),
                    extra=_wav_metadata(audio, samples),
                ),
                self._artifact(
                    staging,
                    "audio.waveform.png",
                    waveform,
                    role="preview",
                    format_name="png",
                    preview_kind="waveform",
                    parent_paths=("audio.wav",),
                    extra=_png_metadata(waveform),
                ),
            )
        if model_id == "mock-mesh":
            mesh = glb_triangle(digest)
            return (
                self._artifact(
                    staging,
                    "mesh.glb",
                    mesh,
                    role="source",
                    format_name="glb",
                    preview_kind=None,
                    parent_paths=(),
                    extra=_glb_metadata(mesh),
                ),
            )
        if model_id == "mock-voxel":
            document = voxel_document(digest)
            payload = voxel_json(document)
            return (
                self._artifact(
                    staging,
                    "voxel.json",
                    payload,
                    role="source",
                    format_name="voxel-json",
                    preview_kind=None,
                    parent_paths=(),
                    extra={
                        "dimensions": document["dimensions"],
                        "occupied_cells": len(document["cells"]),
                        "voxel_size": document["voxel_size"],
                        "representation": document["representation"],
                    },
                ),
            )
        raise RuntimeFault("MODEL_UNAVAILABLE", "The requested model is not served")
