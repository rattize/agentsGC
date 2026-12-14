"""Deterministic media encoders for the mock backends.

Every byte is derived from ``sha256(prompt + seed)``.  No job id, clock,
environment value or external random source participates, so two runs with the
same prompt and seed produce identical files.  Only the Python standard library
is used (``struct``, ``zlib``, ``json``, ``math`` is deliberately avoided).
"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from typing import Any

__all__ = [
    "glb_triangle",
    "media_type_for_format",
    "png_checkerboard",
    "png_waveform",
    "seed_digest",
    "synth_samples",
    "voxel_document",
    "voxel_json",
    "wav_bytes",
]

WAV_RATE = 8000
WAV_SECONDS = 0.5
WAV_CHANNELS = 1
WAV_SAMPLE_WIDTH = 2

_MEDIA_TYPES = {
    "png": "image/png",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "glb": "model/gltf-binary",
    "voxel-json": "application/vnd.creation-studio.voxel+json",
}


def media_type_for_format(format_name: str) -> str:
    return _MEDIA_TYPES.get(format_name, "application/octet-stream")


def seed_digest(prompt: str, seed: int) -> bytes:
    """Return the only entropy source used by the mock media encoders."""
    material = prompt.encode("utf-8") + b"\x00" + str(int(seed)).encode("ascii")
    return hashlib.sha256(material).digest()


# -- PNG --------------------------------------------------------------------


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _encode_gray_png(width: int, height: int, values: bytes) -> bytes:
    if len(values) != width * height:
        raise ValueError("pixel buffer does not match the PNG dimensions")
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        start = y * width
        rows.extend(values[start : start + width])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def png_checkerboard(
    digest: bytes, width: int = 32, height: int = 32, cell: int = 4
) -> bytes:
    """A small grayscale checkerboard with digest-derived shading."""
    values = bytearray(width * height)
    for y in range(height):
        for x in range(width):
            light = ((x // cell) + (y // cell)) % 2 == 0
            base = 40 if light else 215
            noise = digest[(x + y * width) % len(digest)] // 8
            values[y * width + x] = (base + noise) % 256
    return _encode_gray_png(width, height, bytes(values))


def _triangle(index: int, period: int, amplitude: int) -> int:
    if period <= 1:
        return 0
    position = index % period
    half = period // 2
    if half == 0:
        return 0
    folded = position if position < half else period - position
    return (folded * 2 * amplitude) // half - amplitude


def synth_samples(digest: bytes, rate: int = WAV_RATE, seconds: float = WAV_SECONDS) -> list[int]:
    """Integer-only PCM synthesis so the bytes are reproducible everywhere."""
    count = int(rate * seconds)
    period = 48 + (digest[0] % 32)
    amplitude = 5000 + (digest[1] % 64) * 80
    harmonic_period = max(2, period // 2)
    harmonic_amplitude = amplitude // 4
    samples: list[int] = []
    for index in range(count):
        value = _triangle(index, period, amplitude) + _triangle(
            index, harmonic_period, harmonic_amplitude
        )
        samples.append(max(-32768, min(32767, value)))
    return samples


def wav_bytes(samples: list[int], rate: int = WAV_RATE) -> bytes:
    frames = b"".join(struct.pack("<h", sample) for sample in samples)
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(frames))
        + b"WAVE"
        + b"fmt "
        + struct.pack(
            "<IHHIIHH",
            16,
            1,
            WAV_CHANNELS,
            rate,
            rate * WAV_CHANNELS * WAV_SAMPLE_WIDTH,
            WAV_CHANNELS * WAV_SAMPLE_WIDTH,
            16,
        )
        + b"data"
        + struct.pack("<I", len(frames))
        + frames
    )


def png_waveform(samples: list[int], width: int = 128, height: int = 64) -> bytes:
    """Render a deterministic min/max waveform preview as a PNG."""
    background = 16
    values = bytearray([background]) * (width * height)
    total = len(samples)
    if total:
        for x in range(width):
            start = (x * total) // width
            stop = max(start + 1, ((x + 1) * total) // width)
            bucket = samples[start:stop]
            low = min(bucket)
            high = max(bucket)
            top = height - 1 - ((high + 32768) * (height - 1)) // 65535
            bottom = height - 1 - ((low + 32768) * (height - 1)) // 65535
            if top > bottom:
                top, bottom = bottom, top
            for y in range(top, bottom + 1):
                values[y * width + x] = 235
    middle = height // 2
    for x in range(width):
        index = middle * width + x
        if values[index] == background:
            values[index] = 60
    return _encode_gray_png(width, height, bytes(values))


# -- GLB --------------------------------------------------------------------


def glb_triangle(digest: bytes) -> bytes:
    """A valid glTF 2.0 binary containing one embedded triangle."""
    positions = [
        struct.unpack("<f", struct.pack("<f", digest[index] / 255.0))[0]
        for index in range(9)
    ]
    minimum = [min(positions[axis::3]) for axis in range(3)]
    maximum = [max(positions[axis::3]) for axis in range(3)]
    document: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "creation-studio-mock"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "buffers": [{"byteLength": 36}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 36, "target": 34962}],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 3,
                "type": "VEC3",
                "min": minimum,
                "max": maximum,
            }
        ],
    }
    binary = struct.pack("<9f", *positions)
    json_bytes = json.dumps(
        document, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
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


# -- Voxel ------------------------------------------------------------------


def voxel_document(digest: bytes) -> dict[str, Any]:
    """Build a sparse surface Voxel document from the digest bits."""
    dimensions = [4, 4, 4]
    palette = [
        {
            "rgba": [digest[1], digest[2], digest[3], 255],
            "material": "mock",
        }
    ]
    cells: list[list[int]] = []
    bit = 0
    for z in range(dimensions[2]):
        for y in range(dimensions[1]):
            for x in range(dimensions[0]):
                on_surface = (
                    x in (0, dimensions[0] - 1)
                    or y in (0, dimensions[1] - 1)
                    or z in (0, dimensions[2] - 1)
                )
                if not on_surface:
                    continue
                selected = (digest[bit % len(digest)] >> (bit % 8)) & 1
                bit += 1
                if selected or (x == 0 and y == 0 and z == 0):
                    cells.append([x, y, z, 0])
    cells.sort()
    return {
        "version": 1,
        "unit": "m",
        "representation": "surface",
        "voxel_size": 0.1,
        "origin": [0.0, 0.0, 0.0],
        "dimensions": dimensions,
        "palette": palette,
        "cells": cells,
    }


def voxel_json(document: dict[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
