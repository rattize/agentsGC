"""A09/A10/A11/A12: asset import, inspection, tombstoning and delivery."""

from __future__ import annotations

import json
import struct

import pytest

from studio.api import fixtures
from studio.api.errors import ApiError
from studio.storage import objects as objects_module
from tests.core.conftest import assert_schema
from tests.core.fakes import core_app

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
AGENT = {"Authorization": "Bearer fixture-agent-token-00000000000000001"}

PNG = fixtures.png_checkerboard()
WAV = fixtures.wav_tone()
GLB = fixtures.glb_triangle()
VOXEL = fixtures.voxel_json()


def _import(client, headers, key, filename="note.png", data=PNG, project_id="demo"):
    return client.post(
        "/v1/assets",
        params={"project_id": project_id, "filename": filename},
        headers={
            **headers,
            "Idempotency-Key": key,
            "Content-Type": "application/octet-stream",
        },
        content=data,
    )


def _glb_with_external_uri() -> bytes:
    document = {
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 4, "uri": "external.bin"}],
    }
    payload = json.dumps(document).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    total = 12 + 8 + len(payload)
    return (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<I", len(payload))
        + b"JSON"
        + payload
    )


def test_import_idempotency_and_conflict(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        first = _import(client, OPERATOR, "import-key-0001")
        assert first.status_code == 201
        asset = first.json()
        assert_schema("Asset", asset)
        assert asset["origin"] == "imported"
        assert asset["role"] == "source"
        assert asset["format"] == "png"
        assert asset["media_type"] == "image/png"
        assert asset["bytes"] == len(PNG)
        assert first.headers["location"] == f"/v1/assets/{asset['id']}"

        replay = _import(client, OPERATOR, "import-key-0001")
        assert replay.status_code == 201
        assert replay.json()["id"] == asset["id"]

        changed = _import(client, OPERATOR, "import-key-0001", filename="other.png")
        assert changed.status_code == 409
        assert changed.json()["code"] == "IDEMPOTENCY_CONFLICT"

        changed_bytes = _import(client, OPERATOR, "import-key-0001", data=WAV)
        assert changed_bytes.status_code == 409


def test_media_formats_are_detected(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        for index, (name, data, format_name, modality) in enumerate(
            [
                ("tone.wav", WAV, "wav", "audio"),
                ("mesh.glb", GLB, "glb", "mesh"),
                ("block.json", VOXEL, "voxel-json", "voxel"),
            ]
        ):
            response = _import(client, OPERATOR, f"format-key-{index:04d}", name, data)
            assert response.status_code == 201, response.text
            asset = response.json()
            assert asset["format"] == format_name
            assert asset["modality"] == modality
            assert asset["sha256"] == __import__("hashlib").sha256(data).hexdigest()


def test_inspection_metadata_and_previews(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        png = _import(client, OPERATOR, "inspect-key-0001").json()
        inspection = client.get(f"/v1/assets/{png['id']}/inspection", headers=OPERATOR)
        assert inspection.status_code == 200
        assert_schema("Inspection", inspection.json())
        assert inspection.json()["metadata"]["width"] == 8
        assert inspection.json()["metadata"]["height"] == 8
        assert inspection.json()["previews"][0]["asset_id"] == png["id"]

        wav = _import(client, OPERATOR, "inspect-key-0002", "tone.wav", WAV).json()
        wav_inspection = client.get(
            f"/v1/assets/{wav['id']}/inspection", headers=OPERATOR
        ).json()
        assert wav_inspection["metadata"]["sample_rate"] == 8000
        assert wav_inspection["metadata"]["channels"] == 1
        assert wav_inspection["metadata"]["duration_seconds"] > 0

        voxel = _import(client, OPERATOR, "inspect-key-0003", "block.json", VOXEL).json()
        voxel_inspection = client.get(
            f"/v1/assets/{voxel['id']}/inspection", headers=OPERATOR
        ).json()
        assert voxel_inspection["metadata"]["dimensions"] == [2, 2, 2]
        assert voxel_inspection["metadata"]["occupied"] == 1


def test_tag_replacement_and_validation(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        asset = _import(client, OPERATOR, "tag-key-000001").json()
        patched = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=OPERATOR,
            json={"tags": ["alpha", "beta"]},
        )
        assert patched.status_code == 200
        assert patched.json()["tags"] == ["alpha", "beta"]

        replaced = client.patch(
            f"/v1/assets/{asset['id']}", headers=OPERATOR, json={"tags": ["gamma"]}
        )
        assert replaced.json()["tags"] == ["gamma"]

        invalid = client.patch(
            f"/v1/assets/{asset['id']}", headers=OPERATOR, json={"tags": ["Not A Tag"]}
        )
        assert invalid.status_code == 422
        duplicate = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=OPERATOR,
            json={"tags": ["a", "a"]},
        )
        assert duplicate.status_code == 422

        listed = client.get(
            "/v1/assets",
            params={"project_id": "demo", "tag": "gamma"},
            headers=OPERATOR,
        )
        assert [item["id"] for item in listed.json()["items"]] == [asset["id"]]


def test_tombstone_and_active_input_conflict(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        asset = _import(client, OPERATOR, "delete-key-0001").json()
        submitted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "input-key-0001"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "use it"},
                "input_asset_ids": [asset["id"]],
            },
        )
        assert submitted.status_code == 202
        assert submitted.json()["input_asset_ids"] == [asset["id"]]

        conflict = client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT"

        container.jobs.request_cancel(
            container.settings.principal("operator"), submitted.json()["id"]
        )
        deleted = client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR)
        assert deleted.status_code == 204
        assert client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR).status_code == 204
        assert client.get(f"/v1/assets/{asset['id']}", headers=OPERATOR).status_code == 404
        listing = client.get(
            "/v1/assets", params={"project_id": "demo"}, headers=OPERATOR
        )
        assert asset["id"] not in {item["id"] for item in listing.json()["items"]}

        tombstoned_replay = _import(client, OPERATOR, "delete-key-0001")
        assert tombstoned_replay.status_code == 404


def test_delete_requires_operator(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        asset = _import(client, AGENT, "agent-import-01").json()
        forbidden = client.delete(f"/v1/assets/{asset['id']}", headers=AGENT)
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "FORBIDDEN"


def test_content_delivery_and_ranges(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        asset = _import(client, OPERATOR, "range-key-0001").json()
        total = len(PNG)
        full = client.get(f"/v1/assets/{asset['id']}/content", headers=OPERATOR)
        assert full.status_code == 200
        assert full.content == PNG
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["x-content-type-options"] == "nosniff"
        assert full.headers["content-length"] == str(total)
        assert full.headers["content-disposition"].startswith("inline; filename=")

        partial = client.get(
            f"/v1/assets/{asset['id']}/content",
            headers={**OPERATOR, "Range": "bytes=0-7"},
        )
        assert partial.status_code == 206
        assert partial.content == PNG[:8]
        assert partial.headers["content-range"] == f"bytes 0-7/{total}"
        assert partial.headers["content-length"] == "8"

        suffix = client.get(
            f"/v1/assets/{asset['id']}/content",
            headers={**OPERATOR, "Range": "bytes=-4"},
        )
        assert suffix.status_code == 206
        assert suffix.content == PNG[-4:]

        invalid = client.get(
            f"/v1/assets/{asset['id']}/content",
            headers={**OPERATOR, "Range": "bytes=99999-"},
        )
        assert invalid.status_code == 416
        assert invalid.headers["content-range"] == f"bytes */{total}"
        assert_schema("Error", invalid.json())

        attachment = client.get(
            f"/v1/assets/{asset['id']}/content",
            params={"download": "true"},
            headers=OPERATOR,
        )
        assert attachment.headers["content-disposition"].startswith("attachment;")


def test_unsupported_media_and_unsafe_names(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        unsupported = _import(client, OPERATOR, "media-key-0001", "blob.bin", b"not media")
        assert unsupported.status_code == 415
        assert unsupported.json()["code"] == "UNSUPPORTED_MEDIA"

        for index, name in enumerate(["../escape.png", "dir/note.png", "bad\x01.png", ".", ".."]):
            response = _import(
                client, OPERATOR, f"name-key-{index:05d}", name, PNG
            )
            assert response.status_code == 422, name
            assert response.json()["code"] == "INVALID_INPUT"

        external = _import(client, OPERATOR, "glb-key-00001", "mesh.glb", _glb_with_external_uri())
        assert external.status_code == 422

        document = fixtures.voxel_document()
        document["cells"] = [[9, 0, 0, 0]]
        out_of_range = _import(
            client,
            OPERATOR,
            "voxel-key-0001",
            "block.json",
            json.dumps(document).encode("utf-8"),
        )
        assert out_of_range.status_code == 422


def test_upload_limit_and_disk_full(tmp_path, monkeypatch) -> None:
    config = {"limits": {"upload_bytes": 16}}
    with core_app(tmp_path, config=config) as (client, _container):
        response = _import(client, OPERATOR, "large-key-0001")
        assert response.status_code == 413
        assert response.json()["code"] == "TOO_LARGE"

    monkeypatch.setattr(objects_module, "free_bytes", lambda _path: 0)
    with core_app(tmp_path / "full") as (client, container):
        response = _import(client, OPERATOR, "full-key-00001")
        assert response.status_code == 503
        assert response.json()["code"] == "DISK_FULL"
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
        assert [p for p in container.objects.objects_dir.rglob("*") if p.is_file()] == []


def test_asset_list_keyset_pagination(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        ids = []
        for index, name in enumerate(["a.png", "b.png", "c.png"]):
            response = _import(client, OPERATOR, f"page-key-{index:05d}", name)
            assert response.status_code == 201
            ids.append(response.json()["id"])
        first = client.get(
            "/v1/assets", params={"project_id": "demo", "limit": 2}, headers=OPERATOR
        ).json()
        assert len(first["items"]) == 2
        assert first["next_cursor"]
        second = client.get(
            "/v1/assets",
            params={
                "project_id": "demo",
                "limit": 2,
                "cursor": first["next_cursor"],
            },
            headers=OPERATOR,
        ).json()
        seen = [item["id"] for item in first["items"]] + [
            item["id"] for item in second["items"]
        ]
        assert sorted(seen) == sorted(ids)
        assert len(set(seen)) == len(ids)
        assert second["next_cursor"] is None


def test_non_finite_parameters_are_rejected(tmp_path) -> None:
    from tests.core.fakes import FakeClock, build_container

    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(
            principal,
            {
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x", "seed": float("nan")},
            },
            "nan-key-000001",
        )
    assert excinfo.value.status == 422
