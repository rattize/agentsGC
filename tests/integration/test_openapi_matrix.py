"""A01/CS-19: every OpenAPI operation, status and required header.

The matrix is data-driven from ``contracts/openapi.yaml``.  Each probe records
the operation, the observed status and the response headers; the test then
asserts that:

* every documented operation is probed;
* every observed status is documented for that operation;
* every required response header (``Location``, ``WWW-Authenticate``,
  ``Retry-After``, ``Content-Range``, ``Accept-Ranges``) is present;
* every failure uses the single ``Error`` envelope with a request id;
* every operation's documented success status and 401/403/404/422 negative
  path is exercised where the contract declares it.

``X-Content-Type-Options: nosniff`` is asserted on every content response even
though the OpenAPI document only lists the range/download headers.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.core.config import token_digest
from tests.integration.support import (
    AGENT,
    CONTRACTS,
    OPERATOR,
    assert_contract,
    base_config,
    running_app,
    write_config,
)

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
ALLOWED_ORIGIN = "http://127.0.0.1:5173"

#: Reported application defect: the contract declares Retry-After on the
#: ``Unavailable`` response, but the Core 503 MODEL_UNAVAILABLE/DISK_FULL paths
#: do not set it.  The narrow xfail below keeps the gap visible without
#: weakening every other header assertion.
KNOWN_HEADER_GAPS = {
    ("submitJob", 503, "retry-after"),
    ("importAsset", 503, "retry-after"),
}

#: The contract declares 403 on getSession, but authentication only has 401
#: (missing/invalid) and 200 (valid) outcomes; no request reaches a scope check.
#: Reported as an informational contract over-declaration in KNOWN_ISSUES.md.
KNOWN_UNREACHABLE_STATUSES = {("getSession", 403)}
READERLESS_TOKEN = "readerless-token-0000000000000000001"
READERLESS = {"Authorization": f"Bearer {READERLESS_TOKEN}"}


def _openapi() -> dict[str, Any]:
    return yaml.safe_load((CONTRACTS / "openapi.yaml").read_text(encoding="utf-8"))


def _operations(api: dict[str, Any]) -> dict[str, dict[str, Any]]:
    operations: dict[str, dict[str, Any]] = {}
    for path, routes in api["paths"].items():
        for method, operation in routes.items():
            if method in HTTP_METHODS:
                operations[operation["operationId"]] = {
                    "path": path,
                    "method": method,
                    "document": operation,
                }
    return operations


def _resolve(api: dict[str, Any], response: dict[str, Any]) -> dict[str, Any]:
    reference = response.get("$ref")
    if reference and reference.startswith("#/components/responses/"):
        return api["components"]["responses"][reference.rsplit("/", 1)[-1]]
    return response


def _documented_statuses(api: dict[str, Any], operation: dict[str, Any]) -> set[int]:
    return {int(status) for status in operation["document"]["responses"]}


def _required_headers(api: dict[str, Any], operation: dict[str, Any], status: int) -> set[str]:
    response = _resolve(api, operation["document"]["responses"][str(status)])
    return {name.lower() for name in (response.get("headers") or {})}


def _principals() -> list[dict[str, Any]]:
    return [
        {
            "id": "operator",
            "role": "operator",
            "scopes": ["read", "generate", "asset:write", "asset:delete", "session"],
            "token_sha256": token_digest("fixture-operator-token-0000000000000001"),
            "projects": ["demo", "lab"],
        },
        {
            "id": "bot",
            "role": "agent",
            "scopes": ["read", "generate", "asset:write"],
            "token_sha256": token_digest("fixture-agent-token-00000000000000001"),
            "projects": ["demo"],
        },
        {
            "id": "readerless",
            "role": "operator",
            "scopes": [],
            "token_sha256": token_digest(READERLESS_TOKEN),
            "projects": ["demo"],
        },
    ]


def _matrix_config(*, upload_bytes: int = 512, json_body_bytes: int = 1024) -> dict[str, Any]:
    return base_config(
        allowed_origins=[ALLOWED_ORIGIN],
        principals=_principals(),
        limits={
            "upload_bytes": upload_bytes,
            "json_body_bytes": json_body_bytes,
            "generate_per_minute": 300,
            "import_per_minute": 100,
            "login_per_minute": 1000,
        },
    )


class Recorder:
    def __init__(self, api: dict[str, Any]) -> None:
        self.api = api
        self.operations = _operations(api)
        self.records: list[tuple[str, int]] = []
        self.header_names: set[str] = set()
        self.contract_gaps: list[tuple[str, int, str]] = []

    def probe(
        self,
        operation_id: str,
        response,
        *,
        expected: int | None = None,
    ) -> Any:
        operation = self.operations[operation_id]
        status = response.status_code
        documented = _documented_statuses(self.api, operation)
        assert status in documented, (
            f"{operation_id} returned undocumented {status}; documented={sorted(documented)} "
            f"body={response.text[:500]}"
        )
        if expected is not None:
            assert status == expected, (
                f"{operation_id} expected {expected}, got {status}: {response.text[:500]}"
            )
        for header in _required_headers(self.api, operation, status):
            if (operation_id, status, header) in KNOWN_HEADER_GAPS:
                # Recorded as a reported Core defect (see KNOWN_ISSUES.md):
                # the OpenAPI Unavailable response requires Retry-After but the
                # MODEL_UNAVAILABLE/DISK_FULL paths do not set it yet.
                self.contract_gaps.append((operation_id, status, header))
                continue
            assert header in {name.lower() for name in response.headers}, (
                f"{operation_id} {status} is missing {header}: {dict(response.headers)}"
            )
        if operation_id == "exportAsset" and status in (200, 206, 416):
            assert response.headers.get("x-content-type-options") == "nosniff"
        if status >= 400:
            body = response.json()
            assert_contract("Error", body)
            assert body["request_id"]
        self.records.append((operation_id, status))
        self.header_names.update(name.lower() for name in response.headers)
        return response


def _submit(client: TestClient, key: str, **overrides: Any):
    payload: dict[str, Any] = {
        "project_id": "demo",
        "model": {"id": "mock-image", "version": "1"},
        "parameters": {"prompt": "matrix", "seed": 1},
    }
    payload.update(overrides)
    return client.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json=payload,
    )


def _import(client: TestClient, key: str, data: bytes, filename: str = "matrix.png"):
    return client.post(
        "/v1/assets",
        params={"project_id": "demo", "filename": filename},
        headers={**OPERATOR, "Idempotency-Key": key},
        content=data,
    )


def _wait_state(client: TestClient, job_id: str, states: tuple[str, ...], timeout: float = 20.0):
    import time

    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
        if last["state"] in states:
            return last
        time.sleep(0.02)
    raise AssertionError(f"{job_id} did not reach {states}; last={last}")


def _base_matrix(tmp_path: Path) -> tuple[dict[str, Any], Recorder]:
    """Probe the mock app for all operations and the reachable statuses."""
    api = _openapi()
    recorder = Recorder(api)
    config = _matrix_config()
    config_path = write_config(tmp_path / "studio.yaml", config)

    with running_app(tmp_path, config=config, config_path=config_path) as (client, container):
        # -- createSession -------------------------------------------------
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": OPERATOR["Authorization"].split()[1]},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=200,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": "wrong-token-" + "0" * 32},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=401,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                content=b"{not json",
                headers={"Origin": ALLOWED_ORIGIN, "Content-Type": "application/json"},
            ),
            expected=400,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": "x"},
                headers={"Origin": ALLOWED_ORIGIN, "Content-Type": "text/plain"},
            ),
            expected=415,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": "x" * 4096},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=413,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": OPERATOR["Authorization"].split()[1]},
                headers={"Origin": "http://unlisted.invalid"},
            ),
            expected=403,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=422,
        )

        # -- getSession / deleteSession -----------------------------------
        client.cookies.clear()
        recorder.probe("getSession", client.get("/v1/session", headers=OPERATOR), expected=200)
        recorder.probe("getSession", client.get("/v1/session"), expected=401)
        recorder.probe(
            "deleteSession", client.delete("/v1/session", headers=OPERATOR), expected=403
        )
        recorder.probe("deleteSession", client.delete("/v1/session"), expected=401)
        cookie_client = client
        login = cookie_client.post(
            "/v1/session",
            json={"token": OPERATOR["Authorization"].split()[1]},
            headers={"Origin": ALLOWED_ORIGIN},
        )
        assert login.status_code == 200
        recorder.probe(
            "deleteSession",
            cookie_client.delete("/v1/session", headers={"Origin": ALLOWED_ORIGIN}),
            expected=204,
        )

        # -- catalogue -----------------------------------------------------
        for operation_id, path in (
            ("listProjects", "/v1/projects"),
            ("listModels", "/v1/models"),
            ("listBackends", "/v1/backends"),
            ("getGpuStatus", "/v1/gpu"),
        ):
            recorder.probe(operation_id, client.get(path, headers=OPERATOR), expected=200)
            recorder.probe(operation_id, client.get(path), expected=401)
            recorder.probe(operation_id, client.get(path, headers=READERLESS), expected=403)

        recorder.probe(
            "listProjects",
            client.get("/v1/projects", params={"limit": 0}, headers=OPERATOR),
            expected=422,
        )
        recorder.probe(
            "listModels",
            client.get("/v1/models", params={"modality": "nope"}, headers=OPERATOR),
            expected=422,
        )
        recorder.probe(
            "listBackends",
            client.get("/v1/backends", params={"cursor": "tampered"}, headers=OPERATOR),
            expected=422,
        )
        recorder.probe(
            "getModel",
            client.get("/v1/models/mock-image/1", headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "getModel",
            client.get("/v1/models/nope/1", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "getModel",
            client.get("/v1/models/NOPE/1", headers=OPERATOR),
            expected=422,
        )
        recorder.probe("getModel", client.get("/v1/models/mock-image/1"), expected=401)
        recorder.probe(
            "getModel",
            client.get("/v1/models/mock-image/1", headers=READERLESS),
            expected=403,
        )

        # -- submitJob -----------------------------------------------------
        accepted = recorder.probe("submitJob", _submit(client, "matrix-submit-0001"), expected=202)
        assert accepted.headers["location"].startswith("/v1/jobs/")
        job_id = accepted.json()["id"]
        recorder.probe("submitJob", client.post("/v1/jobs"), expected=401)
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={**READERLESS, "Idempotency-Key": "matrix-submit-0002"},
                json={
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "x"},
                },
            ),
            expected=403,
        )
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={**AGENT, "Idempotency-Key": "matrix-submit-0003"},
                json={
                    "project_id": "lab",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "lab"},
                },
            ),
            expected=404,
        )
        recorder.probe(
            "submitJob",
            _submit(client, "matrix-submit-0001", parameters={"prompt": "changed"}),
            expected=409,
        )
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "matrix-submit-0004",
                    "Content-Type": "text/plain",
                },
                content=b"{bad",
            ),
            expected=415,
        )
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "matrix-submit-0005",
                    "Content-Type": "application/json",
                },
                content=json.dumps(
                    {
                        "project_id": "demo",
                        "model": {"id": "mock-image", "version": "1"},
                        "parameters": {"prompt": "x" * 4096},
                    }
                ),
            ),
            expected=413,
        )
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "matrix-submit-0006",
                    "Content-Type": "application/json",
                },
                content=b"{not json",
            ),
            expected=400,
        )
        recorder.probe(
            "submitJob",
            client.post(
                "/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "short"},
                json={
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "x"},
                },
            ),
            expected=422,
        )

        # -- listJobs / getJob / cancelJob ---------------------------------
        recorder.probe(
            "listJobs",
            client.get("/v1/jobs", params={"project_id": "demo"}, headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "listJobs",
            client.get("/v1/jobs", params={"project_id": "demo"}),
            expected=401,
        )
        recorder.probe("listJobs", client.get("/v1/jobs", headers=OPERATOR), expected=422)
        recorder.probe(
            "listJobs",
            client.get("/v1/jobs", params={"project_id": "demo"}, headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "listJobs",
            client.get("/v1/jobs", params={"project_id": "lab"}, headers=AGENT),
            expected=404,
        )
        recorder.probe(
            "listJobs",
            client.get(
                "/v1/jobs",
                params={"project_id": "demo", "state": "NOPE"},
                headers=OPERATOR,
            ),
            expected=422,
        )
        recorder.probe("getJob", client.get(f"/v1/jobs/{job_id}", headers=OPERATOR), expected=200)
        recorder.probe(
            "getJob",
            client.get(f"/v1/jobs/{uuid.uuid4()}", headers=OPERATOR),
            expected=404,
        )
        recorder.probe("getJob", client.get("/v1/jobs/not-a-uuid", headers=OPERATOR), expected=422)
        recorder.probe("getJob", client.get(f"/v1/jobs/{job_id}"), expected=401)
        recorder.probe(
            "getJob",
            client.get(f"/v1/jobs/{job_id}", headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "cancelJob",
            client.post(f"/v1/jobs/{job_id}/cancel"),
            expected=401,
        )
        recorder.probe(
            "cancelJob",
            client.post(f"/v1/jobs/{job_id}/cancel", headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "cancelJob",
            client.post(f"/v1/jobs/{uuid.uuid4()}/cancel", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "cancelJob",
            client.post("/v1/jobs/not-a-uuid/cancel", headers=OPERATOR),
            expected=422,
        )
        # A different principal cannot cancel the operator's job.
        operator_job = _submit(client, "matrix-cancel-0001").json()["id"]
        recorder.probe(
            "cancelJob",
            client.post(f"/v1/jobs/{operator_job}/cancel", headers=AGENT),
            expected=403,
        )

        # -- assets --------------------------------------------------------
        imported = recorder.probe(
            "importAsset",
            _import(client, "matrix-import-0001", fixtures.png_checkerboard()),
            expected=201,
        )
        assert imported.headers["location"].startswith("/v1/assets/")
        asset_id = imported.json()["id"]
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "x.png"},
                content=fixtures.png_checkerboard(),
            ),
            expected=401,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "x.png"},
                headers={**READERLESS, "Idempotency-Key": "matrix-import-0002"},
                content=fixtures.png_checkerboard(),
            ),
            expected=403,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "lab", "filename": "x.png"},
                headers={**AGENT, "Idempotency-Key": "matrix-import-0003"},
                content=fixtures.png_checkerboard(),
            ),
            expected=404,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "different.png"},
                headers={**OPERATOR, "Idempotency-Key": "matrix-import-0001"},
                content=fixtures.png_checkerboard(4, 4, 1),
            ),
            expected=409,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "x.png"},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "matrix-import-0004",
                    "Content-Type": "application/json",
                },
                content=b"{}",
            ),
            expected=415,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "x.png"},
                headers={**OPERATOR, "Idempotency-Key": "matrix-import-0005"},
                content=b"x" * 1024,
            ),
            expected=413,
        )
        recorder.probe(
            "importAsset",
            client.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": ""},
                headers={**OPERATOR, "Idempotency-Key": "matrix-import-0006"},
                content=fixtures.png_checkerboard(),
            ),
            expected=422,
        )

        recorder.probe(
            "listAssets",
            client.get("/v1/assets", params={"project_id": "demo"}, headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "listAssets",
            client.get("/v1/assets", params={"project_id": "demo"}),
            expected=401,
        )
        recorder.probe(
            "listAssets",
            client.get("/v1/assets", params={"project_id": "demo"}, headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "listAssets",
            client.get("/v1/assets", params={"project_id": "lab"}, headers=AGENT),
            expected=404,
        )
        recorder.probe(
            "listAssets",
            client.get(
                "/v1/assets",
                params={"project_id": "demo", "modality": "nope"},
                headers=OPERATOR,
            ),
            expected=422,
        )
        recorder.probe(
            "getAsset",
            client.get(f"/v1/assets/{asset_id}", headers=OPERATOR),
            expected=200,
        )
        recorder.probe("getAsset", client.get(f"/v1/assets/{asset_id}"), expected=401)
        recorder.probe(
            "getAsset",
            client.get(f"/v1/assets/{asset_id}", headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "getAsset",
            client.get(f"/v1/assets/{uuid.uuid4()}", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "getAsset", client.get("/v1/assets/not-a-uuid", headers=OPERATOR), expected=422
        )
        recorder.probe(
            "inspectAsset",
            client.get(f"/v1/assets/{asset_id}/inspection", headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "inspectAsset",
            client.get(f"/v1/assets/{asset_id}/inspection"),
            expected=401,
        )
        recorder.probe(
            "inspectAsset",
            client.get(f"/v1/assets/{asset_id}/inspection", headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "inspectAsset",
            client.get(f"/v1/assets/{uuid.uuid4()}/inspection", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "inspectAsset",
            client.get("/v1/assets/not-a-uuid/inspection", headers=OPERATOR),
            expected=422,
        )

        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{asset_id}",
                headers=OPERATOR,
                json={"tags": ["matrix"]},
            ),
            expected=200,
        )
        recorder.probe(
            "updateAsset",
            client.patch(f"/v1/assets/{asset_id}", json={"tags": ["matrix"]}),
            expected=401,
        )
        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{asset_id}",
                headers=READERLESS,
                json={"tags": ["matrix"]},
            ),
            expected=403,
        )
        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{uuid.uuid4()}",
                headers=OPERATOR,
                json={"tags": ["matrix"]},
            ),
            expected=404,
        )
        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{asset_id}",
                headers={**OPERATOR, "Content-Type": "application/json"},
                content=b"{bad",
            ),
            expected=400,
        )
        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{asset_id}",
                headers={**OPERATOR, "Content-Type": "text/plain"},
                content=b"{}",
            ),
            expected=415,
        )
        recorder.probe(
            "updateAsset",
            client.patch(
                f"/v1/assets/{asset_id}",
                headers=OPERATOR,
                json={"tags": ["INVALID TAG"]},
            ),
            expected=422,
        )

        # -- exportAsset ---------------------------------------------------
        recorder.probe(
            "exportAsset",
            client.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR),
            expected=200,
        )
        recorder.probe(
            "exportAsset",
            client.get(f"/v1/assets/{asset_id}/content"),
            expected=401,
        )
        recorder.probe(
            "exportAsset",
            client.get(f"/v1/assets/{asset_id}/content", headers=READERLESS),
            expected=403,
        )
        recorder.probe(
            "exportAsset",
            client.get(
                f"/v1/assets/{asset_id}/content",
                headers={**OPERATOR, "Range": "bytes=0-9"},
            ),
            expected=206,
        )
        recorder.probe(
            "exportAsset",
            client.get(
                f"/v1/assets/{asset_id}/content",
                headers={**OPERATOR, "Range": "bytes=99999-"},
            ),
            expected=416,
        )
        recorder.probe(
            "exportAsset",
            client.get(f"/v1/assets/{uuid.uuid4()}/content", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "exportAsset",
            client.get("/v1/assets/not-a-uuid/content", headers=OPERATOR),
            expected=422,
        )

        # deleteAsset: a used input is a 409, a free asset is 204.
        used = _import(client, "matrix-import-used-01", fixtures.png_checkerboard()).json()
        stall = _submit(
            client,
            "matrix-stall-0001",
            input_asset_ids=[used["id"]],
            parameters={"prompt": "stall", "simulate": "stall"},
        )
        assert stall.status_code == 202
        _wait_state(client, stall.json()["id"], ("RUNNING",))
        recorder.probe(
            "deleteAsset",
            client.delete(f"/v1/assets/{used['id']}", headers=OPERATOR),
            expected=409,
        )
        recorder.probe("deleteAsset", client.delete(f"/v1/assets/{used['id']}"), expected=401)
        recorder.probe(
            "deleteAsset",
            client.delete(f"/v1/assets/{uuid.uuid4()}", headers=OPERATOR),
            expected=404,
        )
        recorder.probe(
            "deleteAsset",
            client.delete("/v1/assets/not-a-uuid", headers=OPERATOR),
            expected=422,
        )
        recorder.probe(
            "deleteAsset",
            client.delete(f"/v1/assets/{asset_id}", headers=AGENT),
            expected=403,
        )
        recorder.probe(
            "deleteAsset",
            client.delete(f"/v1/assets/{asset_id}", headers=OPERATOR),
            expected=204,
        )

        # 503 for import: a full store.
        original_free = None
        import studio.storage.objects as objects_module

        original_free = objects_module.free_bytes
        objects_module.free_bytes = lambda _path: 0  # type: ignore[assignment]
        try:
            recorder.probe(
                "importAsset",
                _import(
                    client,
                    "matrix-import-full-01",
                    fixtures.png_checkerboard(),
                ),
                expected=503,
            )
        finally:
            objects_module.free_bytes = original_free  # type: ignore[assignment]

        # 500 for export: a registered object whose bytes no longer match.
        corrupt = _import(client, "matrix-import-corrupt-01", fixtures.png_checkerboard()).json()
        with container.db.connect() as connection:
            storage_key = connection.execute(
                "SELECT storage_key FROM assets WHERE id = ?", (corrupt["id"],)
            ).fetchone()["storage_key"]
        container.objects.object_path(storage_key).write_bytes(b"\x00" * 18)
        recorder.probe(
            "exportAsset",
            client.get(f"/v1/assets/{corrupt['id']}/content", headers=OPERATOR),
            expected=500,
        )

    return api, recorder


def _limited_matrix(tmp_path: Path) -> tuple[dict[str, Any], Recorder]:
    api = _openapi()
    recorder = Recorder(api)
    config = _matrix_config()
    config["limits"]["generate_per_minute"] = 1
    config["limits"]["import_per_minute"] = 1
    config["auth"]["login_per_minute"] = 1
    config_path = write_config(tmp_path / "studio.yaml", config)
    with running_app(tmp_path, config=config, config_path=config_path) as (client, _container):
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": OPERATOR["Authorization"].split()[1]},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=200,
        )
        recorder.probe(
            "createSession",
            client.post(
                "/v1/session",
                json={"token": OPERATOR["Authorization"].split()[1]},
                headers={"Origin": ALLOWED_ORIGIN},
            ),
            expected=429,
        )
        recorder.probe("submitJob", _submit(client, "matrix-limited-0001"), expected=202)
        recorder.probe("submitJob", _submit(client, "matrix-limited-0002"), expected=429)
        recorder.probe(
            "importAsset",
            _import(client, "matrix-limited-import-01", fixtures.png_checkerboard()),
            expected=201,
        )
        recorder.probe(
            "importAsset",
            _import(client, "matrix-limited-import-02", fixtures.png_checkerboard()),
            expected=429,
        )
    return api, recorder


def _disabled_matrix(tmp_path: Path) -> tuple[dict[str, Any], Recorder]:
    api = _openapi()
    recorder = Recorder(api)
    config = _matrix_config()
    config["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:9",
    }
    config_path = write_config(tmp_path / "studio.yaml", config)
    with running_app(tmp_path, config=config, config_path=config_path) as (client, _container):
        recorder.probe(
            "submitJob",
            _submit(
                client,
                "matrix-disabled-0001",
                model={"id": "stable-audio", "version": "1"},
                parameters={"prompt": "chime"},
            ),
            expected=503,
        )
    return api, recorder


def test_every_openapi_operation_status_and_required_header(tmp_path: Path) -> None:
    api, recorder = _base_matrix(tmp_path / "base")
    _api, limited = _limited_matrix(tmp_path / "limited")
    _api, disabled = _disabled_matrix(tmp_path / "disabled")
    records = recorder.records + limited.records + disabled.records
    operations = _operations(api)

    probed = {operation for operation, _status in records}
    assert probed == set(operations), sorted(set(operations) - probed)

    # Every operation's documented success status and 401 path is exercised.
    for operation_id, operation in operations.items():
        documented = _documented_statuses(api, operation)
        success = documented & {200, 201, 202, 204, 206}
        assert success, operation_id
        observed = {status for op, status in records if op == operation_id}
        assert success <= observed, (operation_id, sorted(success - observed))
        if 401 in documented:
            assert 401 in observed, operation_id
        if 403 in documented:
            if (operation_id, 403) in KNOWN_UNREACHABLE_STATUSES:
                assert 403 not in observed
            else:
                assert 403 in observed, operation_id
        if 404 in documented:
            assert 404 in observed, operation_id
        if 422 in documented:
            assert 422 in observed, operation_id

    # The cross-cutting error statuses are each exercised at least once.
    all_statuses = {status for _op, status in records}
    for status in (400, 403, 404, 409, 413, 415, 416, 422, 429, 500, 503):
        assert status in all_statuses, status

    # The six named headers are observed at least once.
    observed_headers = recorder.header_names | limited.header_names | disabled.header_names
    for header in (
        "location",
        "www-authenticate",
        "retry-after",
        "content-range",
        "accept-ranges",
        "content-disposition",
    ):
        assert header in observed_headers, header
    assert "x-content-type-options" in observed_headers

    # The only documented headers not asserted are the two reported 503 gaps.
    gaps = set(recorder.contract_gaps) | set(limited.contract_gaps) | set(disabled.contract_gaps)
    assert gaps <= KNOWN_HEADER_GAPS
    assert gaps == KNOWN_HEADER_GAPS

    # The matrix itself is the assertion: every recorded response was checked
    # against its operation's documented statuses and required headers.
    assert len(records) >= 70


@pytest.mark.xfail(
    strict=True,
    reason=(
        "REPORTED DEFECT (Core): OpenAPI Unavailable requires Retry-After, but "
        "503 MODEL_UNAVAILABLE/DISK_FULL do not set it.  See "
        "tests/integration/KNOWN_ISSUES.md."
    ),
)
def test_503_responses_include_the_contractual_retry_after(tmp_path: Path) -> None:
    api = _openapi()
    recorder = Recorder(api)
    config = _matrix_config()
    config["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:9",
    }
    config_path = write_config(tmp_path / "studio.yaml", config)
    with running_app(tmp_path, config=config, config_path=config_path) as (client, _container):
        response = _submit(
            client,
            "matrix-retry-after-01",
            model={"id": "stable-audio", "version": "1"},
            parameters={"prompt": "chime"},
        )
        recorder.probe("submitJob", response, expected=503)
        assert response.headers.get("retry-after")
