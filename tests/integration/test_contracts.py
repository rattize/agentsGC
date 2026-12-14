"""A01: contract validation, fixtures, MCP mapping and the app route table."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from studio.api import fixtures
from studio.app import create_app
from tests.integration.support import (
    AGENT,
    CONTRACTS,
    OPERATOR,
    REPO_ROOT,
    RESPONSE_KINDS,
    assert_contract,
    base_config,
    import_asset,
    parse_glb,
    parse_png,
    parse_voxel,
    parse_wav,
    running_app,
    submit,
    wait_terminal,
    write_config,
)

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
VALIDATED_KINDS: set[str] = set()


def _validate(response, name: str) -> Any:
    assert response.status_code < 400, response.text
    value = response.json()
    assert_contract(name, value)
    VALIDATED_KINDS.add(name)
    return value


def _error(response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    value = response.json()
    assert_contract("Error", value)
    assert value["code"] == code
    VALIDATED_KINDS.add("Error")


def _openapi() -> dict[str, Any]:
    return yaml.safe_load((CONTRACTS / "openapi.yaml").read_text(encoding="utf-8"))


def _response_schema_names(api: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for routes in api["paths"].values():
        for method, operation in routes.items():
            if method not in HTTP_METHODS:
                continue
            for response in operation.get("responses", {}).values():
                if "$ref" in response:
                    reference = response["$ref"]
                    if reference.startswith("#/components/responses/"):
                        response = api["components"]["responses"][
                            reference.rsplit("/", 1)[-1]
                        ]
                content = response.get("content") or {}
                schema = (content.get("application/json") or {}).get("schema") or {}
                reference = schema.get("$ref")
                if reference:
                    names.add(reference.rsplit("/", 1)[-1])
    return names


def _route_table(app) -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()

    def collect(route) -> None:
        if hasattr(route, "effective_route_contexts"):
            for context in route.effective_route_contexts():
                collect(context)
            return
        path = getattr(route, "path_format", None) or getattr(route, "path", None)
        methods = getattr(route, "methods", None) or ()
        if path is None:
            return
        # Only the public API surface is contract-bound.  The optional SPA
        # fallback for web/dist and framework routes are not part of OpenAPI.
        if not path.startswith("/v1"):
            return
        for method in methods:
            if method.lower() in HTTP_METHODS:
                routes.add((path, method.lower()))

    for route in app.routes:
        collect(route)
    return routes


def _operation_ids(api: dict[str, Any]) -> dict[str, tuple[str, str]]:
    operations: dict[str, tuple[str, str]] = {}
    for path, routes in api["paths"].items():
        for method, operation in routes.items():
            if method in HTTP_METHODS:
                operations[operation["operationId"]] = (path, method)
    return operations


def test_repository_contract_validator_passes() -> None:
    completed = subprocess.run(
        [sys.executable, "contracts/validate.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert "OK:" in completed.stdout


def test_examples_match_the_shared_schemas() -> None:
    types = json.loads((CONTRACTS / "schemas" / "types.json").read_text(encoding="utf-8"))
    examples = json.loads(
        (CONTRACTS / "schemas" / "examples.json").read_text(encoding="utf-8")
    )
    for example in examples:
        name = example["schema"]
        assert name in types["$defs"], name
        selected = dict(types)
        selected["$ref"] = f"#/$defs/{name}"
        validator = Draft202012Validator(selected, format_checker=FormatChecker())
        assert validator.is_valid(example["value"]) is example["valid"], example["name"]


def test_fixture_media_is_structurally_valid() -> None:
    png = fixtures.png_checkerboard()
    assert parse_png(png)["width"] == 8
    wav = parse_wav(fixtures.wav_tone())
    assert wav["sample_rate"] == 8000
    glb = parse_glb(fixtures.glb_triangle())
    assert glb["primitives"] == 1
    voxel = parse_voxel(fixtures.voxel_json())
    assert voxel["dimensions"] == [2, 2, 2]
    assert_contract("Voxel", fixtures.voxel_document())
    assert fixtures.detect_media(png) == ("png", "image/png")
    assert fixtures.detect_media(fixtures.wav_tone()) == ("wav", "audio/wav")
    assert fixtures.detect_media(fixtures.glb_triangle()) == ("glb", "model/gltf-binary")
    assert fixtures.detect_media(fixtures.voxel_json()) == (
        "voxel-json",
        "application/vnd.creation-studio.voxel+json",
    )


def test_mcp_tool_mapping_matches_openapi_operations() -> None:
    api = _openapi()
    operations = _operation_ids(api)
    tools = json.loads(
        (CONTRACTS / "interfaces" / "mcp-tools.json").read_text(encoding="utf-8")
    )
    assert len(tools) == len(set(tools.values()))
    assert set(tools.values()) <= set(operations)
    forbidden = {
        "createSession",
        "deleteSession",
        "updateAsset",
        "deleteAsset",
        "importAsset",
    }
    assert not set(tools.values()) & forbidden
    for tool, operation in tools.items():
        assert tool.islower(), tool
        path, method = operations[operation]
        assert path.startswith("/v1/")
        assert method in HTTP_METHODS


def test_openapi_response_kinds_are_covered_by_this_suite() -> None:
    names = _response_schema_names(_openapi())
    assert names == set(RESPONSE_KINDS), sorted(names ^ set(RESPONSE_KINDS))


def test_app_route_table_matches_contract(tmp_path: Path) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config())
    app = create_app(
        data_dir=tmp_path / "data", config_path=config_path, profile="mock"
    )
    routes = _route_table(app)
    contract = {
        (path, method)
        for path, operations in _openapi()["paths"].items()
        for method in operations
        if method in HTTP_METHODS
    }
    assert routes == contract, sorted(routes ^ contract)
    assert not any(getattr(route, "path", None) == "/openapi.json" for route in app.routes)


def test_fake_api_response_kinds_validate(tmp_path: Path) -> None:
    config = base_config()
    with running_app(tmp_path, config=config, profile="fake-api") as (client, _container):
        session = client.post("/v1/session", json={"token": OPERATOR["Authorization"].split()[1]})
        _validate(session, "Session")
        _validate(client.get("/v1/projects", headers=OPERATOR), "ProjectPage")
        _validate(client.get("/v1/models", headers=OPERATOR), "ModelPage")
        _validate(client.get("/v1/models/mock-image/1", headers=OPERATOR), "Model")
        _validate(client.get("/v1/models/stable-audio/1", headers=OPERATOR), "Model")
        _validate(client.get("/v1/backends", headers=OPERATOR), "BackendPage")
        _validate(client.get("/v1/gpu", headers=OPERATOR), "Gpu")

        submitted = submit(client, OPERATOR, "fake-contract-01", prompt="sunrise")
        job = _validate(submitted, "Job")
        assert submitted.status_code == 202
        for _ in range(3):
            job = _validate(client.get(f"/v1/jobs/{job['id']}", headers=OPERATOR), "Job")
        assert job["state"] == "SUCCEEDED"
        assert job["artifact_ids"]
        _validate(
            client.get("/v1/jobs", params={"project_id": "demo"}, headers=OPERATOR),
            "JobPage",
        )
        queued = _validate(
            submit(client, OPERATOR, "fake-contract-02", prompt="cancel me"), "Job"
        )
        _validate(
            client.post(f"/v1/jobs/{queued['id']}/cancel", headers=OPERATOR), "Job"
        )

        imported = import_asset(
            client, OPERATOR, "fake-contract-03", fixtures.png_checkerboard(),
            filename="fixture.png",
        )
        asset = _validate(imported, "Asset")
        assert imported.status_code == 201
        _validate(client.get(f"/v1/assets/{asset['id']}", headers=OPERATOR), "Asset")
        _validate(
            client.get("/v1/assets", params={"project_id": "demo"}, headers=OPERATOR),
            "AssetPage",
        )
        _validate(
            client.get(f"/v1/assets/{asset['id']}/inspection", headers=OPERATOR),
            "Inspection",
        )
        content = client.get(f"/v1/assets/{asset['id']}/content", headers=OPERATOR)
        assert content.status_code == 200
        parse_png(content.content)

        client.cookies.clear()
        _error(client.get("/v1/projects"), 401, "UNAUTHENTICATED")
        _error(client.get("/v1/models/nope/1", headers=OPERATOR), 404, "NOT_FOUND")
        _error(
            client.get(
                "/v1/jobs",
                params={"project_id": "demo", "cursor": "tampered"},
                headers=OPERATOR,
            ),
            422,
            "INVALID_INPUT",
        )
        _error(
            submit(client, OPERATOR, "fake-contract-04", prompt=""), 422, "INVALID_INPUT"
        )

    assert VALIDATED_KINDS == set(RESPONSE_KINDS), sorted(
        set(RESPONSE_KINDS) ^ VALIDATED_KINDS
    )


def test_mock_app_response_kinds_validate(tmp_path: Path) -> None:
    with running_app(tmp_path) as (client, _container):
        session = client.post("/v1/session", json={"token": OPERATOR["Authorization"].split()[1]})
        _validate(session, "Session")
        _validate(client.get("/v1/projects", headers=OPERATOR), "ProjectPage")
        _validate(client.get("/v1/models", headers=OPERATOR), "ModelPage")
        _validate(client.get("/v1/models/mock-image/1", headers=OPERATOR), "Model")
        _validate(client.get("/v1/backends", headers=OPERATOR), "BackendPage")
        _validate(client.get("/v1/gpu", headers=OPERATOR), "Gpu")

        submitted = submit(client, OPERATOR, "mock-contract-01", prompt="contract")
        job = _validate(submitted, "Job")
        assert submitted.status_code == 202
        job = wait_terminal(client, OPERATOR, job["id"])
        _validate(client.get(f"/v1/jobs/{job['id']}", headers=OPERATOR), "Job")
        _validate(
            client.get("/v1/jobs", params={"project_id": "demo"}, headers=OPERATOR),
            "JobPage",
        )
        asset_id = job["artifact_ids"][0]
        _validate(client.get(f"/v1/assets/{asset_id}", headers=OPERATOR), "Asset")
        _validate(
            client.get("/v1/assets", params={"project_id": "demo"}, headers=OPERATOR),
            "AssetPage",
        )
        _validate(
            client.get(f"/v1/assets/{asset_id}/inspection", headers=OPERATOR),
            "Inspection",
        )
        content = client.get(f"/v1/assets/{asset_id}/content", headers=OPERATOR)
        assert content.status_code == 200
        parse_png(content.content)
        _error(client.get(f"/v1/jobs/{uuid.uuid4()}", headers=AGENT), 404, "NOT_FOUND")

    assert VALIDATED_KINDS == set(RESPONSE_KINDS), sorted(
        set(RESPONSE_KINDS) ^ VALIDATED_KINDS
    )
