"""Media detection and inspection from raw bytes.

The MVP allowlist is PNG, WAV, GLB and the Creation Studio voxel JSON document;
OGG is accepted for the Stable Audio stage.  Detection always uses the bytes,
never the client supplied filename or content type.
"""

from __future__ import annotations

import json
import struct
from typing import Any

from studio.core import schema

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
GLB_MAGIC = b"glTF"

MEDIA_TYPES: dict[str, str] = {
    "png": "image/png",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "glb": "model/gltf-binary",
    "voxel-json": "application/vnd.creation-studio.voxel+json",
}

MODALITIES: dict[str, str] = {
    "png": "image",
    "wav": "audio",
    "ogg": "audio",
    "glb": "mesh",
    "voxel-json": "voxel",
}


class UnsupportedMedia(Exception):
    """The bytes are not one of the allowlisted formats."""


class InvalidMedia(Exception):
    """The bytes claim a supported format but are structurally invalid."""


def media_type_for(format_name: str) -> str:
    return MEDIA_TYPES.get(format_name, "application/octet-stream")


def modality_for(format_name: str) -> str | None:
    return MODALITIES.get(format_name)


def detect_media(data: bytes) -> tuple[str, str]:
    if not data:
        raise UnsupportedMedia("empty file")
    if data.startswith(PNG_SIGNATURE):
        return "png", MEDIA_TYPES["png"]
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", MEDIA_TYPES["wav"]
    if data[:4] == b"glTF":
        return "glb", MEDIA_TYPES["glb"]
    if data[:4] == b"OggS":
        return "ogg", MEDIA_TYPES["ogg"]
    try:
        document = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise UnsupportedMedia("unknown media type") from None
    if isinstance(document, dict) and document.get("version") == 1 and "cells" in document:
        return "voxel-json", MEDIA_TYPES["voxel-json"]
    raise UnsupportedMedia("unknown media type")


def inspect(format_name: str, data: bytes) -> dict[str, Any]:
    """Return registered inspection metadata for a validated payload."""
    if format_name == "png":
        return _inspect_png(data)
    if format_name == "wav":
        return _inspect_wav(data)
    if format_name == "glb":
        return _inspect_glb(data)
    if format_name == "voxel-json":
        return _inspect_voxel(data)
    return {}


def _inspect_png(data: bytes) -> dict[str, Any]:
    if len(data) < 33 or data[12:16] != b"IHDR":
        raise InvalidMedia("PNG header is truncated")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0 or width > 65535 or height > 65535:
        raise InvalidMedia("PNG dimensions are not valid")
    return {"width": int(width), "height": int(height)}


def _inspect_wav(data: bytes) -> dict[str, Any]:
    if len(data) < 44:
        raise InvalidMedia("WAV header is truncated")
    position = 12
    sample_rate = channels = bits = 0
    payload_size = 0
    payload_offset = 0
    while position + 8 <= len(data):
        tag = data[position : position + 4]
        (size,) = struct.unpack("<I", data[position + 4 : position + 8])
        body = position + 8
        if tag == b"fmt ":
            if size < 16 or body + 16 > len(data):
                raise InvalidMedia("WAV format chunk is truncated")
            _, channels, sample_rate, _, _, bits = struct.unpack(
                "<HHIIHH", data[body : body + 16]
            )
        elif tag == b"data":
            payload_size = min(size, max(0, len(data) - body))
            payload_offset = body
            break
        position = body + size + (size % 2)
    if sample_rate <= 0 or channels <= 0 or bits <= 0:
        raise InvalidMedia("WAV format chunk is missing")
    frame_bytes = channels * max(1, bits // 8)
    duration = payload_size / float(sample_rate * frame_bytes) if frame_bytes else 0.0
    peak = 0
    if bits == 16 and payload_size >= 2:
        frames = payload_size // 2
        step = max(1, frames // 200_000)
        for index in range(0, frames, step):
            offset = payload_offset + index * 2
            (value,) = struct.unpack("<h", data[offset : offset + 2])
            peak = max(peak, abs(int(value)))
    return {
        "duration_seconds": round(duration, 6),
        "sample_rate": int(sample_rate),
        "channels": int(channels),
        "peak": int(peak),
    }


def _inspect_glb(data: bytes) -> dict[str, Any]:
    if len(data) < 20:
        raise InvalidMedia("GLB header is truncated")
    magic, version, total = struct.unpack("<4sII", data[:12])
    if magic != GLB_MAGIC or version != 2 or total > len(data) or total < 20:
        raise InvalidMedia("GLB header is not valid")
    (json_size,) = struct.unpack("<I", data[12:16])
    if data[16:20] != b"JSON" or 20 + json_size > len(data):
        raise InvalidMedia("GLB JSON chunk is truncated")
    try:
        document = json.loads(data[20 : 20 + json_size].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise InvalidMedia("GLB JSON chunk is not valid") from None
    if not isinstance(document, dict):
        raise InvalidMedia("GLB document is not an object")
    for key in ("buffers", "images"):
        for entry in document.get(key) or ():
            if isinstance(entry, dict) and "uri" in entry:
                raise InvalidMedia("GLB external references are not allowed")
    primitives = 0
    bounds: list[list[float]] = []
    for mesh in document.get("meshes") or ():
        if isinstance(mesh, dict):
            primitives += len(mesh.get("primitives") or ())
    for accessor in document.get("accessors") or ():
        if not isinstance(accessor, dict):
            continue
        minimum = accessor.get("min")
        maximum = accessor.get("max")
        if (
            isinstance(minimum, list)
            and isinstance(maximum, list)
            and len(minimum) == 3
            and len(maximum) == 3
        ):
            bounds.append([float(value) for value in minimum])
            bounds.append([float(value) for value in maximum])
    result: dict[str, Any] = {"primitive_count": int(primitives)}
    if bounds:
        result["bounds"] = [
            [min(point[index] for point in bounds) for index in range(3)],
            [max(point[index] for point in bounds) for index in range(3)],
        ]
    return result


def _inspect_voxel(data: bytes) -> dict[str, Any]:
    try:
        document = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise InvalidMedia("The voxel document is not valid JSON") from None
    if not isinstance(document, dict):
        raise InvalidMedia("The voxel document is not an object")
    try:
        schema.validate("Voxel", document)
    except Exception:
        raise InvalidMedia("The voxel document does not match the contract") from None
    dimensions = [int(value) for value in document["dimensions"]]
    palette_size = len(document["palette"])
    seen: set[tuple[int, int, int]] = set()
    for cell in document["cells"]:
        x, y, z, palette = (int(value) for value in cell)
        if x >= dimensions[0] or y >= dimensions[1] or z >= dimensions[2]:
            raise InvalidMedia("A voxel cell is outside the declared dimensions")
        if palette >= palette_size:
            raise InvalidMedia("A voxel palette index is out of range")
        coordinate = (x, y, z)
        if coordinate in seen:
            raise InvalidMedia("A voxel cell is duplicated")
        seen.add(coordinate)
    return {
        "dimensions": dimensions,
        "occupied": len(seen),
        "representation": str(document.get("representation", "unknown")),
        "voxel_size": float(document["voxel_size"]),
    }
