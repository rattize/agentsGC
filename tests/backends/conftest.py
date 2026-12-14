"""Shared helpers for the offline Backends tests."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import wave
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from studio.backends import build_adapters
from studio.contracts.runtime import Plan, Progress

MOCK_MODELS = ("mock-image", "mock-audio", "mock-mesh", "mock-voxel")


def mock_settings(models: list[object] | None = None, **overrides: object) -> dict[str, object]:
    body: dict[str, object] = {"type": "mock"}
    if models is not None:
        body["models"] = list(models)
    body.update(overrides)
    return {"mock": body}


def build_mock(models: list[object] | None = None, **overrides: object):
    settings = mock_settings(
        list(MOCK_MODELS) if models is None else models, **overrides
    )
    return build_adapters(settings)["mock"]


def make_plan(
    tmp_path: Path,
    *,
    model_id: str = "mock-image",
    parameters: Mapping[str, object] | None = None,
    job_id: str = "job-1",
    fence: str = "fence-1",
    reuse_key: str | None = None,
    lane: str = "cpu",
    staging: Path | None = None,
    timeout_seconds: int = 10,
    backend_id: str = "mock",
) -> Plan:
    directory = staging or (tmp_path / f"staging-{job_id}-{fence}")
    directory.mkdir(parents=True, exist_ok=True)
    return Plan(
        job_id=job_id,
        fence=fence,
        backend_id=backend_id,
        model_id=model_id,
        model_version="1",
        reuse_key=reuse_key or f"{model_id}:1",
        lane=lane,  # type: ignore[arg-type]
        peak_vram_mib=1024 if lane == "gpu" else None,
        timeout_seconds=timeout_seconds,
        parameters=dict(parameters or {"prompt": "a small test pattern", "seed": 7}),
        inputs={},
        staging=directory,
    )


async def run_plan(adapter, plan: Plan):
    progress: list[Progress] = []

    async def emit(item: Progress) -> None:
        progress.append(item)

    result = await adapter.run(plan, emit)
    return result, progress


def artifact_bytes(plan: Plan, artifact) -> bytes:
    return (plan.staging / artifact.relative_path).read_bytes()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_png(data: bytes) -> tuple[int, int, bytes]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position = 8
    chunks: list[tuple[bytes, bytes]] = []
    while position < len(data):
        length = struct.unpack(">I", data[position : position + 4])[0]
        tag = data[position + 4 : position + 8]
        payload = data[position + 8 : position + 8 + length]
        crc = struct.unpack(">I", data[position + 8 + length : position + 12 + length])[0]
        assert crc == zlib.crc32(tag + payload) & 0xFFFFFFFF
        chunks.append((tag, payload))
        position += 12 + length
    assert position == len(data)
    assert chunks[-1][0] == b"IEND"
    width, height, depth, color, compression, filtering, interlace = struct.unpack(
        ">IIBBBBB", chunks[0][1]
    )
    assert chunks[0][0] == b"IHDR"
    assert depth == 8
    assert compression == 0 and filtering == 0 and interlace == 0
    channels = 1 if color == 0 else 3
    raw = zlib.decompress(b"".join(payload for tag, payload in chunks if tag == b"IDAT"))
    assert len(raw) == height * (1 + width * channels)
    for row in range(height):
        assert raw[row * (1 + width * channels)] == 0
    return width, height, raw


def parse_wav(data: bytes) -> dict[str, Any]:
    with wave.open(io.BytesIO(data), "rb") as handle:
        assert handle.getcomptype() == "NONE"
        return {
            "channels": handle.getnchannels(),
            "sample_width": handle.getsampwidth(),
            "rate": handle.getframerate(),
            "frames": handle.getnframes(),
            "duration": handle.getnframes() / handle.getframerate(),
        }


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


def parse_ogg(data: bytes) -> list[dict[str, Any]]:
    """Independent Ogg page parser used to prove the fixture is real audio."""

    pages: list[dict[str, Any]] = []
    position = 0
    while position < len(data):
        assert data[position : position + 4] == b"OggS"
        assert data[position + 4] == 0
        header_type = data[position + 5]
        serial, sequence, stored_crc = struct.unpack_from(
            "<III", data, position + 14
        )
        segments = data[position + 26]
        segment_table = data[position + 27 : position + 27 + segments]
        assert len(segment_table) == segments
        body_start = position + 27 + segments
        body_end = body_start + sum(segment_table)
        page = bytearray(data[position:body_end])
        page[22:26] = b"\x00\x00\x00\x00"
        assert _ogg_crc(bytes(page)) == stored_crc
        pages.append(
            {
                "header_type": header_type,
                "serial": serial,
                "sequence": sequence,
                "body": bytes(data[body_start:body_end]),
            }
        )
        position = body_end
    assert position == len(data)
    return pages


def parse_glb(data: bytes) -> tuple[dict[str, Any], bytes]:
    magic, version, total = struct.unpack("<4sII", data[:12])
    assert magic == b"glTF"
    assert version == 2
    assert total == len(data)
    json_length, json_type = struct.unpack("<I4s", data[12:20])
    assert json_type == b"JSON"
    document = json.loads(data[20 : 20 + json_length])
    position = 20 + json_length
    binary_length, binary_type = struct.unpack("<I4s", data[position : position + 8])
    assert binary_type == b"BIN\x00"
    binary = data[position + 8 : position + 8 + binary_length]
    assert len(binary) == binary_length
    return document, binary


def parse_voxel(data: bytes) -> dict[str, Any]:
    return json.loads(data)


def assert_contained(plan: Plan, relative_path: str) -> Path:
    root = plan.staging.resolve()
    path = (plan.staging / relative_path).resolve()
    assert path.is_relative_to(root)
    assert path.is_file()
    return path
