"""CS-06: generated and imported media are validated from the real bytes."""

from __future__ import annotations

import asyncio
import json
import struct
import zlib

import pytest

from studio.api import fixtures
from studio.contracts.runtime import ArtifactCandidate
from studio.core import media
from studio.core.config import LimitsSettings
from studio.storage.objects import ObjectStore, StorageError
from tests.core.fakes import FakeRuntime, core_app

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _header_only_png() -> bytes:
    ihdr = struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 0)
    return (
        media.PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IEND", b"")
    )


def _glb(document: dict, binary: bytes = b"") -> bytes:
    payload = json.dumps(document, separators=(",", ":")).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    binary += b"\x00" * (-len(binary) % 4)
    total = 12 + 8 + len(payload) + (8 + len(binary) if binary else 0)
    result = (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<I", len(payload))
        + b"JSON"
        + payload
    )
    if binary:
        result += struct.pack("<I", len(binary)) + b"BIN\x00" + binary
    return result


def _candidate(path: str, **overrides) -> ArtifactCandidate:
    values = {
        "relative_path": path,
        "role": "source",
        "format": "png",
        "media_type": "image/png",
        "preview_kind": None,
        "parent_paths": (),
        "metadata": {},
    }
    values.update(overrides)
    return ArtifactCandidate(**values)


@pytest.fixture
def store(tmp_path):
    instance = ObjectStore(
        tmp_path,
        LimitsSettings(max_artifacts=4, max_job_bytes=1024 * 1024),
    )
    instance.ensure_layout()
    return instance


def test_header_only_png_is_rejected() -> None:
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _header_only_png())
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", fixtures.png_checkerboard()[:-6])


# -- R08: the decompressed image stream must carry the declared scanlines -----


def _png(
    width: int,
    height: int,
    color_type: int,
    raw: bytes,
    *,
    bit_depth: int = 8,
    interlace: int = 0,
) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, interlace)
    return (
        media.PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def _rows(rows: list[bytes], *, filter_byte: int = 0) -> bytes:
    return b"".join(bytes([filter_byte]) + row for row in rows)


def _adam7_gray_8(width: int, height: int) -> bytes:
    passes = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
              (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
    raw = bytearray()
    for x0, y0, dx, dy in passes:
        pass_width = (width - x0 + dx - 1) // dx if width > x0 else 0
        pass_height = (height - y0 + dy - 1) // dy if height > y0 else 0
        if pass_width <= 0 or pass_height <= 0:
            continue
        for _ in range(pass_height):
            raw.append(0)
            raw.extend(bytes([7]) * pass_width)
    return bytes(raw)


def test_png_with_an_empty_image_stream_is_rejected() -> None:
    # The audit case: a 1x1 RGB PNG with correct CRCs and zlib end but no pixel.
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(1, 1, 2, b""))
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(1, 1, 0, b"\x00"))  # filter byte but no pixel


def test_png_short_rows_are_rejected() -> None:
    short = _rows([b"\x01\x02\x03", b"\x04\x05"])  # 2x2 RGB, second row short
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(2, 2, 2, short))
    # A single missing row is short too.
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(2, 2, 2, _rows([b"\x01\x02\x03"])))


def test_png_extra_rows_are_rejected() -> None:
    extra = _rows([b"\x01", b"\x02"])  # 1x1 greyscale declares one row
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(1, 1, 0, extra))


def test_png_invalid_filter_bytes_are_rejected() -> None:
    for value in (5, 6, 255):
        with pytest.raises(media.InvalidMedia):
            media.inspect("png", _png(1, 1, 0, bytes([value, 0])))


def test_png_invalid_colour_and_bit_depth_combinations_are_rejected() -> None:
    for color_type, bit_depth in ((2, 4), (3, 16), (4, 1), (6, 2), (0, 3)):
        with pytest.raises(media.InvalidMedia):
            media.inspect("png", _png(1, 1, color_type, b"\x00" + b"\x00" * 8,
                                      bit_depth=bit_depth))


def test_png_bounded_streaming_rejects_a_huge_extra_stream() -> None:
    # 1x1 greyscale needs two bytes; a megabyte of trailing rows must be
    # rejected from the streamed output instead of being buffered.
    raw = _rows([b"\x00"]) + b"\x00" * (1024 * 1024)
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(1, 1, 0, raw))


def test_valid_non_interlaced_png_is_accepted() -> None:
    payload = fixtures.png_checkerboard()
    assert media.inspect("png", payload) == {
        "width": 8,
        "height": 8,
        "bit_depth": 8,
        "color_type": 0,
    }
    rgb = _rows([bytes(range(6)), bytes(range(6, 12))])
    assert media.inspect("png", _png(2, 2, 2, rgb))["width"] == 2


def test_valid_adam7_interlaced_png_is_accepted() -> None:
    raw = _adam7_gray_8(8, 8)
    inspected = media.inspect("png", _png(8, 8, 0, raw, interlace=1))
    assert (inspected["width"], inspected["height"]) == (8, 8)
    # An interlaced image with a missing pass row is still rejected.
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _png(8, 8, 0, raw[:-9], interlace=1))


# -- S09: mandatory palette and bounded deflate -------------------------------


def _indexed_png(
    palette: bytes | None = b"\x00\x00\x00\xff\xff\xff",
    *,
    width: int = 1,
    height: int = 1,
    bit_depth: int = 8,
    interlace: int = 0,
    raw: bytes = b"\x00\x01",
    palette_after_idat: bool = False,
) -> bytes:
    """A tiny indexed PNG; ``raw`` is one filter byte plus palette indices."""
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 3, 0, 0, interlace)
    chunks: list[tuple[bytes, bytes]] = [(b"IHDR", ihdr)]
    if palette is not None and not palette_after_idat:
        chunks.append((b"PLTE", palette))
    chunks.append((b"IDAT", zlib.compress(raw, 9)))
    if palette is not None and palette_after_idat:
        chunks.append((b"PLTE", palette))
    chunks.append((b"IEND", b""))
    return media.PNG_SIGNATURE + b"".join(_png_chunk(tag, body) for tag, body in chunks)


def _corrupt_deflate_png() -> bytes:
    """Correct chunk CRCs around a deflate stream that cannot be inflated."""
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        media.PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", b"not a zlib stream")
        + _png_chunk(b"IEND", b"")
    )


def test_indexed_png_requires_a_palette() -> None:
    # The audit case: a 1x1 indexed image with the right row length and CRCs.
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _indexed_png(None))


def test_valid_indexed_png_is_accepted() -> None:
    inspected = media.inspect("png", _indexed_png())
    assert (inspected["width"], inspected["height"]) == (1, 1)
    assert inspected["color_type"] == 3
    # A 2-bit image may only index up to four palette entries.
    small = _indexed_png(
        b"\x00\x00\x00" * 4,
        bit_depth=2,
        raw=b"\x00\x03",
    )
    assert media.inspect("png", small)["bit_depth"] == 2


def test_indexed_png_palette_is_bounded_and_ordered() -> None:
    for palette in (b"\x00\x00", b"", b"\x00" * (257 * 3)):
        with pytest.raises(media.InvalidMedia):
            media.inspect("png", _indexed_png(palette))
    # The palette must precede the image data.
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _indexed_png(palette_after_idat=True))
    # A greyscale image has no palette.
    grey = (
        media.PNG_SIGNATURE
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + _png_chunk(b"PLTE", b"\x00\x00\x00")
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\x00", 9))
        + _png_chunk(b"IEND", b"")
    )
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", grey)


def test_corrupt_deflate_with_a_valid_crc_is_rejected() -> None:
    with pytest.raises(media.InvalidMedia):
        media.inspect("png", _corrupt_deflate_png())


def test_import_rejects_a_missing_palette_and_a_corrupt_stream(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        cases = (
            ("indexed.png", _indexed_png(None)),
            ("deflate.png", _corrupt_deflate_png()),
        )
        for index, (name, data) in enumerate(cases):
            response = client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": name},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": f"invalid-png-{index:04d}",
                    "Content-Type": "application/octet-stream",
                },
                content=data,
            )
            assert response.status_code == 422, (name, response.text)
            assert response.json()["code"] == "INVALID_INPUT"
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
        assert list(container.objects.incoming_dir.iterdir()) == []


def test_import_accepts_a_valid_indexed_png(tmp_path) -> None:
    payload = _indexed_png()
    with core_app(tmp_path) as (client, container):
        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "indexed.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "valid-indexed-0001",
                "Content-Type": "application/octet-stream",
            },
            content=payload,
        )
        assert response.status_code == 201, response.text
        content = client.get(f"/v1/assets/{response.json()['id']}/content", headers=OPERATOR)
        assert content.status_code == 200
        assert content.content == payload
        inspection = client.get(
            f"/v1/assets/{response.json()['id']}/inspection", headers=OPERATOR
        )
        assert inspection.json()["metadata"]["color_type"] == 3


class CorruptArtifactRuntime(FakeRuntime):
    """A runtime that writes a structurally invalid PNG as its only artifact."""

    def _write_artifacts(self, plan, kind):
        plan.staging.mkdir(parents=True, exist_ok=True)
        (plan.staging / "out.png").write_bytes(_corrupt_deflate_png())
        return (
            ArtifactCandidate(
                relative_path="out.png",
                role="source",
                format="png",
                media_type="image/png",
                preview_kind=None,
                parent_paths=(),
                metadata={"width": 1, "height": 1},
            ),
        )


def test_generated_corrupt_png_is_artifact_invalid(tmp_path) -> None:
    with core_app(tmp_path, runtime=CorruptArtifactRuntime()) as (client, container):
        accepted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "corrupt-artifact-01"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "corrupt"},
            },
        )
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]

        async def drive() -> None:
            await container.dispatcher.tick()
            await container.dispatcher.drain()

        asyncio.run(drive())
        document = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "ARTIFACT_INVALID"
        assert document["artifact_ids"] == []
        assert container.assets.artifacts_for_job(job_id) == []
        assert [path for path in container.objects.objects_dir.rglob("*") if path.is_file()] == []


def test_import_rejects_a_png_without_scanlines(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "empty.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "empty-scanline-01",
                "Content-Type": "application/octet-stream",
            },
            content=_png(1, 1, 2, b""),
        )
        assert response.status_code == 422, response.text
        assert list(container.objects.incoming_dir.iterdir()) == []
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0



def test_truncated_wav_is_rejected() -> None:
    with pytest.raises(media.InvalidMedia):
        media.inspect("wav", fixtures.wav_tone()[:-6])


def test_wav_data_size_must_match_payload() -> None:
    data = bytearray(fixtures.wav_tone())
    data[40:44] = struct.pack("<I", struct.unpack("<I", data[40:44])[0] + 8)
    with pytest.raises(media.InvalidMedia):
        media.inspect("wav", bytes(data))


def test_glb_declared_length_and_extensions() -> None:
    valid = fixtures.glb_triangle()
    declared = struct.unpack("<I", valid[8:12])[0]
    with pytest.raises(media.InvalidMedia):
        media.inspect("glb", valid[:8] + struct.pack("<I", declared + 4) + valid[12:])

    document = {
        "asset": {"version": "2.0"},
        "extensionsRequired": ["KHR_draco_mesh_compression"],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [{"componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    with pytest.raises(media.InvalidMedia):
        media.inspect("glb", _glb(document))


def test_glb_external_uri_is_rejected() -> None:
    document = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 4, "uri": "https://evil.example/data.bin"}],
    }
    with pytest.raises(media.InvalidMedia):
        media.inspect("glb", _glb(document))


def test_invalid_ogg_header_is_rejected() -> None:
    with pytest.raises(media.InvalidMedia):
        media.inspect("ogg", b"OggS" + b"\x00" * 23)


def test_collect_rejects_declared_format_and_mime_mismatch(store) -> None:
    staging = store.new_staging("mismatch-fence")
    (staging / "out.bin").write_bytes(fixtures.wav_tone())
    with pytest.raises(StorageError) as excinfo:
        store.collect([_candidate("out.bin")], staging)
    assert excinfo.value.code == "ARTIFACT_INVALID"
    assert [path for path in store.objects_dir.rglob("*") if path.is_file()] == []


def test_collect_ignores_spoofed_core_metadata(store) -> None:
    payload = fixtures.png_checkerboard()
    staging = store.new_staging("spoof-fence")
    (staging / "out.png").write_bytes(payload)
    collected = store.collect(
        [
            _candidate(
                "out.png",
                metadata={
                    "bytes": 999,
                    "sha256": "0" * 64,
                    "width": 1,
                    "height": 1,
                    "custom": "kept",
                },
            )
        ],
        staging,
    )[0]
    import hashlib

    assert collected.bytes == len(payload)
    assert collected.sha256 == hashlib.sha256(payload).hexdigest()
    assert collected.metadata["width"] == 8
    assert collected.metadata["height"] == 8
    assert collected.metadata.get("bytes") != 999
    assert collected.metadata.get("sha256") != "0" * 64
    assert collected.metadata["custom"] == "kept"


def test_import_rejects_truncated_and_corrupt_media(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        for index, (name, data) in enumerate(
            [
                ("header.png", _header_only_png()),
                ("truncated.png", fixtures.png_checkerboard()[:-6]),
                ("truncated.wav", fixtures.wav_tone()[:-6]),
                ("bad.ogg", b"OggS" + b"\x00" * 23),
            ]
        ):
            response = client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": name},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": f"bad-media-{index:04d}",
                    "Content-Type": "application/octet-stream",
                },
                content=data,
            )
            assert response.status_code in (415, 422), (name, response.text)
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
        assert container.objects.cleanup_incoming() == 0


def test_corrupt_registered_object_is_not_streamed(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        response = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "note.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "corrupt-key-0001",
                "Content-Type": "application/octet-stream",
            },
            content=fixtures.png_checkerboard(),
        )
        assert response.status_code == 201
        asset = response.json()
        with container.db.connect() as connection:
            key = connection.execute(
                "SELECT storage_key FROM assets WHERE id = ?", (asset["id"],)
            ).fetchone()["storage_key"]
        path = container.objects.object_path(key)
        original = path.read_bytes()
        path.write_bytes(b"\x00" * len(original))

        content = client.get(f"/v1/assets/{asset['id']}/content", headers=OPERATOR)
        assert content.status_code == 500
        assert content.json()["code"] == "INTERNAL"
        with container.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM audit_log WHERE kind = 'asset_corrupt'"
            ).fetchone()[0] == 1
