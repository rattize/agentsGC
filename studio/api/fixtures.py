"""Deterministic fixture media for the test-only fake API.

These bytes are canned examples of the public formats.  The real deterministic
mock backends (owned by the Backends role) live in ``studio/backends``.
"""

from __future__ import annotations

import json
import math
import struct
import zlib
from typing import Any


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def png_checkerboard(width: int = 8, height: int = 8, cell: int = 2) -> bytes:
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            value = 0 if ((x // cell) + (y // cell)) % 2 == 0 else 255
            rows.append(value)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def wav_tone(frequency: float = 440.0, seconds: float = 0.25, rate: int = 8000) -> bytes:
    frames = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * frequency * index / rate)))
        for index in range(int(rate * seconds))
    )
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(frames))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(frames))
        + frames
    )


def glb_triangle() -> bytes:
    document: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "creation-studio-fixture"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": 36}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": 36, "target": 34962}
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": [0.0, 0.0, 0.0],
                "max": [1.0, 1.0, 0.0],
            }
        ],
    }
    binary = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * (-len(json_bytes) % 4)
    binary += b"\x00" * (-len(binary) % 4)
    total = 12 + 8 + len(json_bytes) + 8 + len(binary)
    return (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<I", len(json_bytes))
        + b"JSON"
        + json_bytes
        + struct.pack("<I", len(binary))
        + b"BIN\x00"
        + binary
    )


def voxel_document() -> dict[str, Any]:
    return {
        "version": 1,
        "unit": "m",
        "representation": "surface",
        "voxel_size": 0.1,
        "origin": [0.0, 0.0, 0.0],
        "dimensions": [2, 2, 2],
        "palette": [{"rgba": [255, 128, 0, 255], "material": "fixture"}],
        "cells": [[0, 1, 0, 0]],
    }


def voxel_json() -> bytes:
    return json.dumps(voxel_document(), sort_keys=True, separators=(",", ":")).encode("utf-8")


def detect_media(data: bytes) -> tuple[str, str]:
    """Return ``(format, media_type)`` from the actual bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if data[:4] == b"glTF":
        return "glb", "model/gltf-binary"
    if data[:4] == b"OggS":
        return "ogg", "audio/ogg"
    try:
        document = json.loads(data)
    except ValueError:
        return "bin", "application/octet-stream"
    if isinstance(document, dict) and document.get("version") == 1 and "cells" in document:
        return "voxel-json", "application/vnd.creation-studio.voxel+json"
    return "bin", "application/octet-stream"


def media_type_for_format(format_name: str) -> str:
    return {
        "png": "image/png",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "glb": "model/gltf-binary",
        "voxel-json": "application/vnd.creation-studio.voxel+json",
        "mp4": "video/mp4",
        "webm": "video/webm",
    }.get(format_name, "application/octet-stream")
