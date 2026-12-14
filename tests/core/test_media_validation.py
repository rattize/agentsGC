"""CS-06: generated and imported media are validated from the real bytes."""

from __future__ import annotations

import json
import struct
import zlib

import pytest

from studio.api import fixtures
from studio.contracts.runtime import ArtifactCandidate
from studio.core import media
from studio.core.config import LimitsSettings
from studio.storage.objects import ObjectStore, StorageError
from tests.core.fakes import core_app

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
