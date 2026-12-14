"""A01/A02/A03/A10/A11/A12 against the test-only fake API."""

from __future__ import annotations

import uuid

from tests.core.conftest import assert_schema

PNG_ASSET = "44444444-4444-4444-8444-444444444444"
WAV_ASSET = "33333333-3333-4333-8333-333333333333"

SUBMIT = {
    "project_id": "demo",
    "model": {"id": "mock-image", "version": "1"},
    "parameters": {"prompt": "sunrise", "seed": 12},
}


def _submit(client, headers, key: str = "submit-key-0001", body: dict | None = None):
    return client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": key},
        json=body or SUBMIT,
    )


def test_catalogue_and_gpu(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        models = client.get("/v1/models", headers=operator_headers)
        assert models.status_code == 200
        assert_schema("ModelPage", models.json())
        ids = {item["id"] for item in models.json()["items"]}
        assert {"mock-image", "mock-audio", "mock-mesh", "mock-voxel", "stable-audio"} <= ids

        detail = client.get("/v1/models/mock-image/1", headers=operator_headers)
        assert detail.status_code == 200
        assert_schema("Model", detail.json())

        gpu = client.get("/v1/gpu", headers=operator_headers)
        assert_schema("Gpu", gpu.json())

        backends = client.get("/v1/backends", headers=operator_headers)
        assert_schema("BackendPage", backends.json())


def test_submit_idempotency_and_polling(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        first = _submit(client, operator_headers)
        assert first.status_code == 202
        job = first.json()
        assert_schema("Job", job)
        assert first.headers["location"] == f"/v1/jobs/{job['id']}"
        assert job["state"] == "QUEUED"

        replay = _submit(client, operator_headers)
        assert replay.status_code == 202
        assert replay.json()["id"] == job["id"]

        conflict = _submit(
            client,
            operator_headers,
            body={**SUBMIT, "parameters": {"prompt": "different", "seed": 1}},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        states = []
        for _ in range(3):
            response = client.get(f"/v1/jobs/{job['id']}", headers=operator_headers)
            assert response.status_code == 200
            assert_schema("Job", response.json())
            states.append(response.json()["state"])
        assert states[-1] == "SUCCEEDED"
        final = client.get(f"/v1/jobs/{job['id']}", headers=operator_headers).json()
        assert len(final["artifact_ids"]) == 1

        asset = client.get(f"/v1/assets/{final['artifact_ids'][0]}", headers=operator_headers)
        assert asset.status_code == 200
        assert_schema("Asset", asset.json())


def test_unavailable_model_is_503(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        response = _submit(
            client,
            operator_headers,
            key="submit-key-0002",
            body={
                "project_id": "demo",
                "model": {"id": "stable-audio", "version": "1"},
                "parameters": {"prompt": "chime"},
            },
        )
        assert response.status_code == 503
        assert response.json()["code"] == "MODEL_UNAVAILABLE"


def test_unknown_model_is_404(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        response = _submit(
            client,
            operator_headers,
            key="submit-key-0003",
            body={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "9"},
                "parameters": {"prompt": "x"},
            },
        )
        assert response.status_code == 404


def test_parameter_schema_is_enforced(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        response = _submit(
            client,
            operator_headers,
            key="submit-key-0004",
            body={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"seed": 1},
            },
        )
        assert response.status_code == 422
        assert response.json()["code"] == "INVALID_INPUT"


def test_cancel_job(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        job = _submit(client, operator_headers, key="cancel-key-0001").json()
        cancelled = client.post(f"/v1/jobs/{job['id']}/cancel", headers=operator_headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "CANCELLED"
        assert cancelled.json()["artifact_ids"] == []
        assert_schema("Job", cancelled.json())


def test_export_range_and_inspection(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        full = client.get(f"/v1/assets/{PNG_ASSET}/content", headers=operator_headers)
        assert full.status_code == 200
        assert full.headers["content-type"] == "image/png"
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["x-content-type-options"] == "nosniff"
        assert full.content.startswith(b"\x89PNG")
        total = len(full.content)

        partial = client.get(
            f"/v1/assets/{PNG_ASSET}/content",
            headers={**operator_headers, "Range": "bytes=0-7"},
        )
        assert partial.status_code == 206
        assert partial.content == full.content[:8]
        assert partial.headers["content-range"] == f"bytes 0-7/{total}"

        invalid = client.get(
            f"/v1/assets/{PNG_ASSET}/content",
            headers={**operator_headers, "Range": "bytes=999999-"},
        )
        assert invalid.status_code == 416
        assert invalid.headers["content-range"] == f"bytes */{total}"

        inspection = client.get(
            f"/v1/assets/{PNG_ASSET}/inspection", headers=operator_headers
        )
        assert inspection.status_code == 200
        assert_schema("Inspection", inspection.json())
        assert inspection.json()["previews"]

        wav_inspection = client.get(
            f"/v1/assets/{WAV_ASSET}/inspection", headers=operator_headers
        )
        assert_schema("Inspection", wav_inspection.json())
        kinds = {preview["kind"] for preview in wav_inspection.json()["previews"]}
        assert "waveform" in kinds


def test_import_tag_and_delete(make_client, operator_headers, agent_headers) -> None:
    with make_client("fake-api") as client:
        png = client.get(f"/v1/assets/{PNG_ASSET}/content", headers=operator_headers).content
        imported = client.post(
            "/v1/assets",
            params={"filename": "note.png", "project_id": "demo"},
            headers={**operator_headers, "Idempotency-Key": "import-key-0001"},
            content=png,
        )
        assert imported.status_code == 201
        asset = imported.json()
        assert_schema("Asset", asset)
        assert asset["origin"] == "imported"
        assert imported.headers["location"] == f"/v1/assets/{asset['id']}"

        replay = client.post(
            "/v1/assets",
            params={"filename": "note.png", "project_id": "demo"},
            headers={**operator_headers, "Idempotency-Key": "import-key-0001"},
            content=png,
        )
        assert replay.status_code == 201
        assert replay.json()["id"] == asset["id"]

        patched = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=operator_headers,
            json={"tags": ["alpha", "beta"]},
        )
        assert patched.status_code == 200
        assert patched.json()["tags"] == ["alpha", "beta"]

        bad_tag = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=operator_headers,
            json={"tags": ["Not A Tag"]},
        )
        assert bad_tag.status_code == 422

        assert (
            client.delete(f"/v1/assets/{asset['id']}", headers=agent_headers).status_code
            == 403
        )
        assert (
            client.delete(f"/v1/assets/{asset['id']}", headers=operator_headers).status_code
            == 204
        )
        assert (
            client.delete(f"/v1/assets/{asset['id']}", headers=operator_headers).status_code
            == 204
        )
        assert (
            client.get(f"/v1/assets/{asset['id']}", headers=operator_headers).status_code
            == 404
        )
        listing = client.get(
            "/v1/assets", params={"project_id": "demo"}, headers=operator_headers
        )
        assert asset["id"] not in {item["id"] for item in listing.json()["items"]}


def test_unsupported_import_is_415(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        response = client.post(
            "/v1/assets",
            params={"filename": "blob.bin", "project_id": "demo"},
            headers={**operator_headers, "Idempotency-Key": "import-key-0002"},
            content=b"not a known media type",
        )
        assert response.status_code == 415
        assert response.json()["code"] == "UNSUPPORTED_MEDIA"


def test_invalid_cursor_and_foreign_project(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        tampered = client.get(
            "/v1/assets",
            params={"project_id": "demo", "cursor": "not-a-cursor"},
            headers=operator_headers,
        )
        assert tampered.status_code == 422
        assert tampered.json()["code"] == "INVALID_INPUT"

        foreign = client.get(
            "/v1/assets", params={"project_id": "lab"}, headers=operator_headers
        )
        assert foreign.status_code == 404


def test_invalid_job_id_is_422(make_client, operator_headers) -> None:
    with make_client("fake-api") as client:
        response = client.get(f"/v1/jobs/{uuid.uuid4()}", headers=operator_headers)
        # uuid4 is well formed but unknown
        assert response.status_code == 404
        malformed = client.get("/v1/jobs/not-a-uuid", headers=operator_headers)
        assert malformed.status_code == 422
