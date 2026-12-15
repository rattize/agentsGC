"""Media detection and inspection from real bytes.

The MVP allowlist is PNG, WAV, GLB and the Creation Studio voxel JSON document;
OGG is accepted for the Stable Audio stage.  Detection always uses the bytes,
never the client supplied filename or content type.  Validation reads the whole
structure (chunk CRCs, stream completeness, chunk bounds) and derives every
Core-owned inspection value from those bytes.
"""

from __future__ import annotations

import json
import math
import struct
import zlib
from typing import Any, BinaryIO

from studio.core import schema

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
GLB_MAGIC = b"glTF"
OGG_CAPTURE = b"OggS"

MAX_DIMENSION = 32768
MAX_PIXELS = 100_000_000
MAX_GLB_JSON_BYTES = 64 * 1024 * 1024

#: PNG colour type -> channel count and the bit depths the specification allows.
PNG_CHANNELS: dict[int, int] = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
PNG_BIT_DEPTHS: dict[int, tuple[int, ...]] = {
    0: (1, 2, 4, 8, 16),
    2: (8, 16),
    3: (1, 2, 4, 8),
    4: (8, 16),
    6: (8, 16),
}

#: Adam7 passes as ``(x start, y start, x step, y step)``.
ADAM7_PASSES: tuple[tuple[int, int, int, int], ...] = (
    (0, 0, 8, 8),
    (4, 0, 8, 8),
    (0, 4, 4, 8),
    (2, 0, 4, 4),
    (0, 2, 2, 4),
    (1, 0, 2, 2),
    (0, 1, 1, 2),
)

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

#: Adapter supplied values with these keys are ignored: the registered value is
#: always derived from the validated bytes.
CORE_METADATA_KEYS = frozenset(
    {
        "format",
        "media_type",
        "bytes",
        "sha256",
        "width",
        "height",
        "bit_depth",
        "color_type",
        "duration_seconds",
        "sample_rate",
        "channels",
        "sample_width",
        "frames",
        "peak",
        "primitive_count",
        "vertex_count",
        "triangle_count",
        "buffer_bytes",
        "bounds",
        "dimensions",
        "occupied",
        "occupied_cells",
        "voxel_size",
        "representation",
    }
)


class UnsupportedMedia(Exception):
    """The bytes are not one of the allowlisted formats."""


class InvalidMedia(Exception):
    """The bytes claim a supported format but are structurally invalid."""


def media_type_for(format_name: str) -> str:
    return MEDIA_TYPES.get(format_name, "application/octet-stream")


def modality_for(format_name: str) -> str | None:
    return MODALITIES.get(format_name)


def _load_json(data: bytes) -> Any:
    def reject(value: str) -> None:
        raise ValueError(f"non-finite number {value} is not allowed")

    return json.loads(data, parse_constant=reject)


def detect_media(data: bytes) -> tuple[str, str]:
    if not data:
        raise UnsupportedMedia("empty file")
    if data.startswith(PNG_SIGNATURE):
        return "png", MEDIA_TYPES["png"]
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav", MEDIA_TYPES["wav"]
    if data[:4] == GLB_MAGIC:
        return "glb", MEDIA_TYPES["glb"]
    if data[:4] == OGG_CAPTURE:
        return "ogg", MEDIA_TYPES["ogg"]
    try:
        document = _load_json(data)
    except (ValueError, UnicodeDecodeError):
        raise UnsupportedMedia("unknown media type") from None
    if isinstance(document, dict) and document.get("version") == 1 and "cells" in document:
        return "voxel-json", MEDIA_TYPES["voxel-json"]
    raise UnsupportedMedia("unknown media type")


def detect_path(path: str | bytes | int) -> tuple[str, str]:
    """Detect a format from a path, using the smallest possible prefix."""
    with open(path, "rb") as handle:
        prefix = handle.read(12)
        if prefix.startswith(PNG_SIGNATURE):
            return "png", MEDIA_TYPES["png"]
        if prefix[:4] == b"RIFF" and prefix[8:12] == b"WAVE":
            return "wav", MEDIA_TYPES["wav"]
        if prefix[:4] == GLB_MAGIC:
            return "glb", MEDIA_TYPES["glb"]
        if prefix[:4] == OGG_CAPTURE:
            return "ogg", MEDIA_TYPES["ogg"]
        handle.seek(0)
        return detect_media(handle.read())


def inspect(format_name: str, data: bytes) -> dict[str, Any]:
    """Return registered inspection metadata for an in-memory payload."""
    from io import BytesIO

    return inspect_stream(format_name, BytesIO(data), len(data))


def inspect_stream(format_name: str, handle: BinaryIO, size: int) -> dict[str, Any]:
    """Validate ``handle`` (positioned at zero) and derive inspection values."""
    if size <= 0:
        raise InvalidMedia("The payload is empty")
    handle.seek(0)
    if format_name == "png":
        return _inspect_png(handle, size)
    if format_name == "wav":
        return _inspect_wav(handle, size)
    if format_name == "glb":
        return _inspect_glb(handle, size)
    if format_name == "voxel-json":
        return _inspect_voxel(handle, size)
    if format_name == "ogg":
        return _inspect_ogg(handle, size)
    raise UnsupportedMedia("unknown media type")


def inspect_path(format_name: str, path: str | bytes | int, size: int) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return inspect_stream(format_name, handle, size)


def _read_exact(handle: BinaryIO, count: int, message: str) -> bytes:
    data = handle.read(count)
    if len(data) != count:
        raise InvalidMedia(message)
    return data


class _ScanlineLayout:
    """Validate the decompressed PNG image stream without buffering it.

    The declared colour layout fixes the exact number of scanlines and the row
    length of every pass.  The validator consumes the inflate output in bounded
    pieces, checking one filter byte per row and the expected row length, so an
    empty, short or padded stream is rejected as soon as it diverges.
    """

    def __init__(
        self, width: int, height: int, bit_depth: int, color_type: int, interlace: int
    ) -> None:
        bits_per_pixel = PNG_CHANNELS[color_type] * bit_depth
        passes = ADAM7_PASSES if interlace == 1 else ((0, 0, 1, 1),)
        segments: list[tuple[int, int]] = []
        for x_start, y_start, x_step, y_step in passes:
            if width <= x_start or height <= y_start:
                continue
            pass_width = (width - x_start + x_step - 1) // x_step
            pass_height = (height - y_start + y_step - 1) // y_step
            row_bytes = (pass_width * bits_per_pixel + 7) // 8
            segments.append((row_bytes, pass_height))
        self._segments = segments
        self._index = 0
        self._rows_left = segments[0][1] if segments else 0
        self._row_bytes = segments[0][0] if segments else 0
        self._row_remaining = 0
        self._need_filter = True

    def feed(self, data: bytes) -> None:
        position = 0
        length = len(data)
        while position < length:
            if self._index >= len(self._segments):
                raise InvalidMedia("PNG image data has extra scanlines")
            if self._need_filter:
                value = data[position]
                position += 1
                if value > 4:
                    raise InvalidMedia("PNG scanline filter is not valid")
                self._row_remaining = self._row_bytes
                self._need_filter = False
                continue
            step = min(self._row_remaining, length - position)
            position += step
            self._row_remaining -= step
            if self._row_remaining == 0:
                self._need_filter = True
                self._rows_left -= 1
                if self._rows_left == 0:
                    self._index += 1
                    if self._index < len(self._segments):
                        self._row_bytes, self._rows_left = self._segments[self._index]

    def finish(self) -> None:
        if self._index < len(self._segments):
            raise InvalidMedia("PNG image data is incomplete")


def _inspect_png(handle: BinaryIO, size: int) -> dict[str, Any]:
    if size < 8 or _read_exact(handle, 8, "PNG signature is truncated") != PNG_SIGNATURE:
        raise InvalidMedia("PNG signature is not valid")
    position = 8
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    layout: _ScanlineLayout | None = None
    saw_idat = False
    saw_iend = False
    saw_plte = False
    decompressor = zlib.decompressobj()
    expanded = 0
    expected_limit = MAX_PIXELS * 8 + 1024 * 1024

    def inflate(data: bytes) -> bytes:
        # A corrupt deflate stream is a media defect, never a server error.
        try:
            return decompressor.decompress(data, 1024 * 1024)
        except zlib.error:
            raise InvalidMedia("PNG image data is not valid") from None

    while position < size:
        if position + 12 > size:
            raise InvalidMedia("PNG chunk header is truncated")
        length, tag = struct.unpack(">I4s", _read_exact(handle, 8, "PNG chunk is truncated"))
        if length > size - position - 12:
            raise InvalidMedia("PNG chunk is truncated")
        data = _read_exact(handle, length, "PNG chunk is truncated")
        (crc,) = struct.unpack(">I", _read_exact(handle, 4, "PNG chunk is truncated"))
        if (zlib.crc32(tag + data) & 0xFFFFFFFF) != crc:
            raise InvalidMedia("PNG chunk CRC is not valid")
        if tag == b"IHDR":
            if ihdr is not None or position != 8 or length != 13:
                raise InvalidMedia("PNG IHDR is not valid")
            ihdr = struct.unpack(">IIBBBBB", data)
            width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
            if width <= 0 or height <= 0:
                raise InvalidMedia("PNG dimensions are not valid")
            if width > MAX_DIMENSION or height > MAX_DIMENSION or width * height > MAX_PIXELS:
                raise InvalidMedia("PNG dimensions exceed the supported limit")
            if color_type not in PNG_CHANNELS or bit_depth not in PNG_BIT_DEPTHS[color_type]:
                raise InvalidMedia("PNG colour layout is not valid")
            if compression != 0 or filter_method != 0 or interlace not in (0, 1):
                raise InvalidMedia("PNG compression settings are not valid")
            layout = _ScanlineLayout(width, height, bit_depth, color_type, interlace)
        elif tag == b"PLTE":
            if ihdr is None or layout is None:
                raise InvalidMedia("PNG PLTE appears before IHDR")
            if saw_plte:
                raise InvalidMedia("PNG PLTE is duplicated")
            if saw_idat:
                raise InvalidMedia("PNG PLTE appears after IDAT")
            if color_type in (0, 4):
                raise InvalidMedia("PNG PLTE is not allowed for a greyscale image")
            if length == 0 or length % 3 != 0 or length > 256 * 3:
                raise InvalidMedia("PNG PLTE is not valid")
            entries = length // 3
            if color_type == 3 and entries > (1 << ihdr[2]):
                raise InvalidMedia("PNG PLTE has more entries than the bit depth allows")
            saw_plte = True
        elif tag == b"IDAT":
            if ihdr is None or layout is None:
                raise InvalidMedia("PNG IDAT appears before IHDR")
            if ihdr[3] == 3 and not saw_plte:
                # An indexed image is meaningless without its palette.
                raise InvalidMedia("PNG palette is missing")
            saw_idat = True
            remaining = data
            while True:
                chunk = inflate(remaining)
                expanded += len(chunk)
                if expanded > expected_limit:
                    raise InvalidMedia("PNG image data exceeds the supported limit")
                layout.feed(chunk)
                remaining = decompressor.unconsumed_tail
                if not remaining:
                    break
        elif tag == b"IEND":
            if length != 0:
                raise InvalidMedia("PNG IEND is not valid")
            saw_iend = True
            position += 12 + length
            break
        position += 12 + length
    if ihdr is None or layout is None or not saw_idat or not saw_iend:
        raise InvalidMedia("PNG is truncated or incomplete")
    if ihdr[3] == 3 and not saw_plte:
        raise InvalidMedia("PNG palette is missing")
    while True:
        chunk = inflate(b"")
        if not chunk:
            break
        expanded += len(chunk)
        if expanded > expected_limit:
            raise InvalidMedia("PNG image data exceeds the supported limit")
        layout.feed(chunk)
    try:
        decompressor.flush()
    except zlib.error:
        raise InvalidMedia("PNG image data is not valid") from None
    if not decompressor.eof:
        raise InvalidMedia("PNG image data is incomplete")
    layout.finish()
    width, height, bit_depth, color_type = ihdr[:4]
    return {
        "width": int(width),
        "height": int(height),
        "bit_depth": int(bit_depth),
        "color_type": int(color_type),
    }


def _inspect_wav(handle: BinaryIO, size: int) -> dict[str, Any]:
    if size < 44:
        raise InvalidMedia("WAV header is truncated")
    header = _read_exact(handle, 12, "WAV header is truncated")
    if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        raise InvalidMedia("WAV container is not valid")
    (riff_size,) = struct.unpack("<I", header[4:8])
    if riff_size + 8 != size:
        raise InvalidMedia("WAV declared length does not match the payload")
    position = 12
    fmt: tuple[int, int, int, int, int, int] | None = None
    payload_size = 0
    payload_offset = 0
    while position + 8 <= size:
        handle.seek(position)
        tag, length = struct.unpack("<4sI", _read_exact(handle, 8, "WAV chunk is truncated"))
        body = position + 8
        if length > size - body:
            raise InvalidMedia("WAV chunk is truncated")
        if tag == b"fmt ":
            if length < 16:
                raise InvalidMedia("WAV format chunk is truncated")
            handle.seek(body)
            fmt = struct.unpack(
                "<HHIIHH", _read_exact(handle, 16, "WAV format chunk is truncated")
            )
        elif tag == b"data":
            payload_size = length
            payload_offset = body
            if body + length != size:
                raise InvalidMedia("WAV data chunk size does not match the payload")
            break
        position = body + length + (length % 2)
    if fmt is None or payload_size <= 0 or payload_offset <= 0:
        raise InvalidMedia("WAV format or data chunk is missing")
    format_tag, channels, sample_rate, byte_rate, block_align, bits = fmt
    if format_tag != 1 or bits != 16:
        raise InvalidMedia("WAV must be 16-bit PCM")
    if channels <= 0 or sample_rate <= 0:
        raise InvalidMedia("WAV channel layout is not valid")
    if block_align != channels * 2 or byte_rate != sample_rate * block_align:
        raise InvalidMedia("WAV block alignment is not valid")
    if payload_size % block_align != 0:
        raise InvalidMedia("WAV data is not frame aligned")
    frames = payload_size // block_align
    peak = 0
    handle.seek(payload_offset)
    remaining = payload_size
    while remaining > 0:
        chunk = handle.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise InvalidMedia("WAV data is truncated")
        remaining -= len(chunk)
        if len(chunk) % 2:
            chunk = chunk[:-1]
        if chunk:
            for (value,) in struct.iter_unpack("<h", chunk):
                magnitude = abs(int(value))
                if magnitude > peak:
                    peak = magnitude
    return {
        "duration_seconds": round(frames / float(sample_rate), 6),
        "sample_rate": int(sample_rate),
        "channels": int(channels),
        "sample_width": int(bits // 8),
        "frames": int(frames),
        "peak": int(peak),
    }


def _iter_uris(value: Any):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "uri" and isinstance(item, str):
                yield item
            yield from _iter_uris(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_uris(item)


def _inspect_glb(handle: BinaryIO, size: int) -> dict[str, Any]:
    if size < 20:
        raise InvalidMedia("GLB header is truncated")
    magic, version, total = struct.unpack("<4sII", _read_exact(handle, 12, "GLB header is truncated"))
    if magic != GLB_MAGIC or version != 2:
        raise InvalidMedia("GLB header is not valid")
    if total != size:
        raise InvalidMedia("GLB declared length does not match the payload")
    json_size, json_type = struct.unpack(
        "<I4s", _read_exact(handle, 8, "GLB JSON chunk is truncated")
    )
    if json_type != b"JSON" or json_size % 4 != 0:
        raise InvalidMedia("GLB JSON chunk is not valid")
    if json_size > MAX_GLB_JSON_BYTES or 20 + json_size > total:
        raise InvalidMedia("GLB JSON chunk is truncated")
    payload = _read_exact(handle, json_size, "GLB JSON chunk is truncated")
    try:
        document = _load_json(payload.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise InvalidMedia("GLB JSON chunk is not valid") from None
    if not isinstance(document, dict):
        raise InvalidMedia("GLB document is not an object")

    binary_length = 0
    position = 20 + json_size
    if position < total:
        bin_size, bin_type = struct.unpack(
            "<I4s", _read_exact(handle, 8, "GLB BIN chunk is truncated")
        )
        if bin_type != b"BIN\x00" or position + 8 + bin_size != total:
            raise InvalidMedia("GLB BIN chunk is not valid")
        binary_length = bin_size

    required = document.get("extensionsRequired")
    if required:
        raise InvalidMedia("GLB requires an unapproved extension")
    for uri in _iter_uris(document):
        if not uri.startswith("data:"):
            raise InvalidMedia("GLB external references are not allowed")
    for key in ("buffers", "images"):
        for entry in document.get(key) or ():
            if not isinstance(entry, dict):
                continue
            uri = entry.get("uri")
            if isinstance(uri, str) and not uri.startswith("data:"):
                raise InvalidMedia("GLB external references are not allowed")
            if key == "buffers" and "uri" not in entry:
                length = entry.get("byteLength")
                if not isinstance(length, int) or length < 0 or length > binary_length:
                    raise InvalidMedia("GLB buffer exceeds the BIN chunk")
    primitives = 0
    vertices = 0
    bounds: list[list[float]] = []
    for mesh in document.get("meshes") or ():
        if isinstance(mesh, dict):
            primitives += len(mesh.get("primitives") or ())
    for accessor in document.get("accessors") or ():
        if not isinstance(accessor, dict):
            continue
        count = accessor.get("count")
        if isinstance(count, int) and count > 0:
            vertices = max(vertices, int(count))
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
    result: dict[str, Any] = {
        "primitive_count": int(primitives),
        "vertex_count": int(vertices),
        "triangle_count": int(vertices // 3) if vertices else 0,
        "buffer_bytes": int(binary_length),
    }
    if bounds:
        result["bounds"] = [
            [min(point[index] for point in bounds) for index in range(3)],
            [max(point[index] for point in bounds) for index in range(3)],
        ]
    return result


def _inspect_voxel(handle: BinaryIO, size: int) -> dict[str, Any]:
    try:
        document = _load_json(handle.read())
    except (ValueError, UnicodeDecodeError):
        raise InvalidMedia("The voxel document is not valid JSON") from None
    if not isinstance(document, dict):
        raise InvalidMedia("The voxel document is not an object")
    try:
        schema.validate("Voxel", document)
    except Exception:
        raise InvalidMedia("The voxel document does not match the contract") from None
    dimensions = [int(value) for value in document["dimensions"]]
    if any(value <= 0 or value > MAX_DIMENSION for value in dimensions):
        raise InvalidMedia("The voxel dimensions are not valid")
    if math.prod(dimensions) > MAX_PIXELS:
        raise InvalidMedia("The voxel volume exceeds the supported limit")
    palette_size = len(document["palette"])
    seen: set[tuple[int, int, int]] = set()
    for cell in document["cells"]:
        x, y, z, palette = (int(value) for value in cell)
        if x < 0 or y < 0 or z < 0:
            raise InvalidMedia("A voxel cell is outside the declared dimensions")
        if x >= dimensions[0] or y >= dimensions[1] or z >= dimensions[2]:
            raise InvalidMedia("A voxel cell is outside the declared dimensions")
        if palette < 0 or palette >= palette_size:
            raise InvalidMedia("A voxel palette index is out of range")
        coordinate = (x, y, z)
        if coordinate in seen:
            raise InvalidMedia("A voxel cell is duplicated")
        seen.add(coordinate)
    return {
        "dimensions": dimensions,
        "occupied": len(seen),
        "occupied_cells": len(seen),
        "representation": str(document.get("representation", "unknown")),
        "voxel_size": float(document["voxel_size"]),
    }


_OGG_CRC_TABLE: list[int] | None = None


def _ogg_crc_table() -> list[int]:
    global _OGG_CRC_TABLE
    if _OGG_CRC_TABLE is None:
        table = []
        for index in range(256):
            value = index << 24
            for _ in range(8):
                value = ((value << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if value & 0x80000000 else (value << 1) & 0xFFFFFFFF
            table.append(value)
        _OGG_CRC_TABLE = table
    return _OGG_CRC_TABLE


def _ogg_crc(data: bytes) -> int:
    table = _ogg_crc_table()
    value = 0
    for byte in data:
        value = ((value << 8) & 0xFFFFFFFF) ^ table[((value >> 24) & 0xFF) ^ byte]
    return value


def _inspect_ogg(handle: BinaryIO, size: int) -> dict[str, Any]:
    position = 0
    pages = 0
    first_packet: bytes | None = None
    while position < size:
        handle.seek(position)
        header = _read_exact(handle, 27, "OGG page header is truncated")
        if header[:4] != OGG_CAPTURE or header[4] != 0:
            raise InvalidMedia("OGG page header is not valid")
        (declared_crc,) = struct.unpack("<I", header[22:26])
        segments = header[26]
        table = _read_exact(handle, segments, "OGG segment table is truncated")
        body_size = sum(table)
        if position + 27 + segments + body_size > size:
            raise InvalidMedia("OGG page is truncated")
        body = _read_exact(handle, body_size, "OGG page is truncated")
        raw = bytearray(header + table + body)
        raw[22:26] = b"\x00\x00\x00\x00"
        if _ogg_crc(bytes(raw)) != declared_crc:
            raise InvalidMedia("OGG page checksum is not valid")
        if first_packet is None and body:
            first_packet = body
        pages += 1
        position += 27 + segments + body_size
    if pages == 0 or position != size:
        raise InvalidMedia("OGG stream is incomplete")
    if first_packet is None:
        raise InvalidMedia("OGG stream contains no packets")
    if not (
        first_packet.startswith(b"OpusHead")
        or first_packet.startswith(b"\x01vorbis")
        or first_packet.startswith(b"\x7fFLAC")
        or first_packet.startswith(b"Speex   ")
    ):
        raise InvalidMedia("OGG codec header is not recognised")
    return {"container": "ogg", "pages": pages}
