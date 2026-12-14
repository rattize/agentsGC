from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from creation_mcp.errors import TRANSPORT_MESSAGE
from creation_mcp.tools import MAX_INLINE_IMAGE_BYTES, TOOL_NAMES, TOOLS

from conftest import (
    ASSET_ID,
    BASE_URL,
    JOB_ID,
    PNG_BYTES,
    PREVIEW_ID,
    SHA256,
    TOKEN,
    asset_document,
    assert_token_absent,
    decoded_image,
    error_document,
    error_response,
    gpu_document,
    image_blocks,
    inspection_document,
    job_document,
    json_response,
    model_document,
    page,
    png_of_size,
    preview_document,
)

CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "interfaces" / "mcp-tools.json"

MINIMAL_ARGS: dict[str, dict[str, Any]] = {
    "list_projects": {},
    "list_models": {},
    "get_model": {"model_id": "mock-image", "version": "1"},
    "get_gpu_status": {},
    "submit_job": {
        "project_id": "demo",
        "model_id": "mock-image",
        "model_version": "1",
        "parameters": {"prompt": "a quiet test"},
        "idempotency_key": "submit-key-0001",
    },
    "get_job": {"job_id": JOB_ID},
    "list_jobs": {"project_id": "demo"},
    "cancel_job": {"job_id": JOB_ID},
    "list_assets": {"project_id": "demo"},
    "get_asset": {"asset_id": ASSET_ID},
    "inspect_asset": {"asset_id": ASSET_ID},
    "export_asset": {"asset_id": ASSET_ID},
}


def _explode(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("no HTTP request expected")


def test_tool_manifest_matches_the_contract() -> None:
    manifest = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert list(TOOL_NAMES) == list(manifest)
    assert {tool.name for tool in TOOLS} == set(manifest)
    for tool in TOOLS:
        assert tool.description
        assert tool.input_schema["type"] == "object"
        assert tool.input_schema["additionalProperties"] is False


def test_submit_job_schema_requires_the_contract_fields() -> None:
    tool = next(item for item in TOOLS if item.name == "submit_job")
    required = set(tool.input_schema["required"])
    assert required == {"project_id", "parameters", "idempotency_key"}
    properties = tool.input_schema["properties"]
    assert properties["model"]["required"] == ["id", "version"]
    assert {"id", "version"} <= set(properties["model"]["properties"])
    # Flat aliases remain accepted for older callers.
    assert {"model_id", "model_version"} <= set(properties)
    assert properties["priority"]["default"] == "normal"


def test_submit_job_schema_expresses_the_model_reference_alternatives() -> None:
    tool = next(item for item in TOOLS if item.name == "submit_job")
    choice = tool.input_schema["oneOf"]
    assert isinstance(choice, list) and len(choice) == 2
    object_shape, alias_shape = choice
    assert object_shape["required"] == ["model"]
    assert object_shape["not"] == {
        "anyOf": [{"required": ["model_id"]}, {"required": ["model_version"]}]
    }
    assert alias_shape["required"] == ["model_id", "model_version"]
    assert alias_shape["not"] == {"required": ["model"]}
    # The alternatives are published on the same object schema, which still
    # rejects unknown properties.
    assert tool.input_schema["additionalProperties"] is False
    assert "oneOf" not in next(
        item.input_schema for item in TOOLS if item.name != "submit_job"
    )


def test_submit_job_schema_matches_the_documented_decision() -> None:
    """D23: exactly one model reference is required and they are exclusive."""

    from jsonschema import Draft202012Validator

    tool = next(item for item in TOOLS if item.name == "submit_job")
    validator = Draft202012Validator(tool.input_schema)
    base = {
        "project_id": "demo",
        "parameters": {"prompt": "a quiet test"},
        "idempotency_key": "submit-key-0001",
    }
    valid = [
        {**base, "model": {"id": "mock-image", "version": "1"}},
        {**base, "model_id": "mock-image", "model_version": "1"},
    ]
    invalid = [
        base,
        {**base, "model": {"id": "mock-image", "version": "1"}, "model_id": "mock-image"},
        {**base, "model": {"id": "mock-image", "version": "1"}, "model_version": "1"},
        {**base, "model_id": "mock-image"},
        {**base, "model_version": "1"},
        {
            **base,
            "model": {"id": "mock-image", "version": "1"},
            "model_id": "mock-image",
            "model_version": "1",
        },
    ]
    for arguments in valid:
        assert validator.is_valid(arguments), arguments
    for arguments in invalid:
        assert not validator.is_valid(arguments), arguments


def test_export_asset_accepts_no_destination() -> None:
    tool = next(item for item in TOOLS if item.name == "export_asset")
    assert set(tool.input_schema["properties"]) == {"asset_id"}


@pytest.mark.asyncio
async def test_list_projects_request_and_success(run_tool) -> None:
    payload = page([{"id": "demo", "name": "Demo Project"}])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/v1/projects"
        assert dict(request.url.params) == {"limit": "5", "cursor": "abc"}
        return json_response(200, payload)

    result, recorder = await run_tool(handler, "list_projects", {"limit": 5, "cursor": "abc"})
    assert result.is_error is False
    assert result.structured_content == payload
    assert "1 project" in result.content[0].text
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_list_models_request_and_success(run_tool) -> None:
    payload = page([model_document()])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        assert dict(request.url.params) == {"modality": "image"}
        return json_response(200, payload)

    result, _ = await run_tool(handler, "list_models", {"modality": "image"})
    assert result.structured_content == payload
    assert "1 model" in result.content[0].text


@pytest.mark.asyncio
async def test_get_model_request_and_success(run_tool) -> None:
    payload = model_document()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models/mock-image/1"
        return json_response(200, payload)

    result, _ = await run_tool(
        handler, "get_model", {"model_id": "mock-image", "version": "1"}
    )
    assert result.structured_content == payload
    assert "mock-image@1" in result.content[0].text
    assert "ready" in result.content[0].text


@pytest.mark.asyncio
async def test_get_gpu_status_request_and_success(run_tool) -> None:
    payload = gpu_document()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/gpu"
        return json_response(200, payload)

    result, _ = await run_tool(handler, "get_gpu_status")
    assert result.structured_content == payload
    assert "GPU IDLE" in result.content[0].text
    assert "24000 of 24576 MiB free" in result.content[0].text


@pytest.mark.asyncio
async def test_submit_job_request_body_and_immediate_return(run_tool) -> None:
    payload = job_document(state="QUEUED")
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return json_response(202, payload, headers={"Location": f"/v1/jobs/{JOB_ID}"})

    result, _ = await run_tool(
        handler,
        "submit_job",
        {
            "project_id": "demo",
            "model_id": "mock-image",
            "model_version": "1",
            "parameters": {"prompt": "a quiet test", "seed": 7},
            "input_asset_ids": [ASSET_ID],
            "priority": "interactive",
            "idempotency_key": "submit-key-0001",
        },
    )
    assert captured["method"] == "POST"
    assert captured["path"] == "/v1/jobs"
    assert captured["headers"]["idempotency-key"] == "submit-key-0001"
    assert captured["body"] == {
        "project_id": "demo",
        "model": {"id": "mock-image", "version": "1"},
        "parameters": {"prompt": "a quiet test", "seed": 7},
        "input_asset_ids": [ASSET_ID],
        "priority": "interactive",
    }
    assert result.is_error is False
    assert result.structured_content == payload
    assert result.structured_content["id"] == JOB_ID
    assert "Accepted job" in result.content[0].text


@pytest.mark.asyncio
async def test_submit_job_omits_optional_fields_when_absent(run_tool) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return json_response(202, job_document())

    result, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    assert result.is_error is False
    assert set(captured["body"]) == {"project_id", "model", "parameters"}


@pytest.mark.asyncio
async def test_submit_job_accepts_the_model_object_reference(run_tool) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return json_response(202, job_document())

    result, _ = await run_tool(
        handler,
        "submit_job",
        {
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "a quiet test"},
            "idempotency_key": "submit-key-0001",
        },
    )
    assert result.is_error is False
    assert captured["body"]["model"] == {"id": "mock-image", "version": "1"}


@pytest.mark.asyncio
async def test_get_job_request_and_summary(run_tool) -> None:
    payload = job_document(
        state="RUNNING", progress={"stage": "sampling", "percent": 42.5}
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/jobs/{JOB_ID}"
        return json_response(200, payload)

    result, _ = await run_tool(handler, "get_job", {"job_id": JOB_ID})
    assert result.structured_content == payload
    assert "RUNNING" in result.content[0].text
    assert "42.5%" in result.content[0].text


@pytest.mark.asyncio
async def test_list_jobs_request_and_success(run_tool) -> None:
    payload = page([job_document(state="FAILED")])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/jobs"
        assert dict(request.url.params) == {
            "project_id": "demo",
            "state": "FAILED",
            "limit": "10",
        }
        return json_response(200, payload)

    result, _ = await run_tool(
        handler, "list_jobs", {"project_id": "demo", "state": "FAILED", "limit": 10}
    )
    assert result.structured_content == payload
    assert "1 job" in result.content[0].text


@pytest.mark.asyncio
async def test_cancel_job_request_and_success(run_tool) -> None:
    payload = job_document(state="CANCELLING")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/jobs/{JOB_ID}/cancel"
        return json_response(200, payload)

    result, _ = await run_tool(handler, "cancel_job", {"job_id": JOB_ID})
    assert result.structured_content == payload
    assert "Cancel requested" in result.content[0].text
    assert "CANCELLING" in result.content[0].text


@pytest.mark.asyncio
async def test_list_assets_request_and_success(run_tool) -> None:
    payload = page([asset_document()])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/assets"
        assert dict(request.url.params) == {
            "project_id": "demo",
            "modality": "image",
            "tag": "draft",
        }
        return json_response(200, payload)

    result, _ = await run_tool(
        handler,
        "list_assets",
        {"project_id": "demo", "modality": "image", "tag": "draft"},
    )
    assert result.structured_content == payload
    assert "1 asset" in result.content[0].text


@pytest.mark.asyncio
async def test_get_asset_request_and_success(run_tool) -> None:
    payload = asset_document()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/assets/{ASSET_ID}"
        return json_response(200, payload)

    result, _ = await run_tool(handler, "get_asset", {"asset_id": ASSET_ID})
    assert result.structured_content == payload
    assert "image/png" in result.content[0].text


@pytest.mark.asyncio
async def test_inspect_asset_returns_metadata_and_relative_urls(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/assets/{ASSET_ID}/inspection"
        return json_response(200, payload)

    result, recorder = await run_tool(handler, "inspect_asset", {"asset_id": ASSET_ID})
    assert result.structured_content == payload
    assert result.structured_content["previews"][0]["content_url"].startswith("/v1/assets/")
    assert image_blocks(result) == []
    assert "1 preview" in result.content[0].text
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_export_asset_returns_a_relative_download_url(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}":
            return json_response(200, asset_document())
        if request.url.path == f"/v1/assets/{ASSET_ID}/content":
            assert request.headers["range"] == "bytes=0-0"
            return httpx.Response(
                206,
                content=b"\x89",
                headers={"Content-Type": "image/png", "Content-Range": "bytes 0-0/40"},
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, recorder = await run_tool(handler, "export_asset", {"asset_id": ASSET_ID})
    assert result.is_error is False
    data = result.structured_content
    assert data == {
        "asset_id": ASSET_ID,
        "download_url": f"/v1/assets/{ASSET_ID}/content?download=true",
        "media_type": "image/png",
        "bytes": len(PNG_BYTES),
        "sha256": SHA256,
    }
    assert not data["download_url"].startswith("http")
    assert [request.url.path for request in recorder.requests] == [
        f"/v1/assets/{ASSET_ID}",
        f"/v1/assets/{ASSET_ID}/content",
    ]


@pytest.mark.asyncio
async def test_export_asset_surfaces_content_errors(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}":
            return json_response(200, asset_document())
        return error_response(404, "NOT_FOUND")

    result, _ = await run_tool(handler, "export_asset", {"asset_id": ASSET_ID})
    assert result.is_error is True
    assert result.structured_content["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_inspect_asset_inlines_the_first_png_preview(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200, asset_document(id=PREVIEW_ID, role="preview", bytes=len(PNG_BYTES))
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert result.structured_content == payload
    images = image_blocks(result)
    assert len(images) == 1
    assert images[0].mime_type == "image/png"
    assert decoded_image(result) == PNG_BYTES
    assert "attached" in result.content[0].text
    assert len(recorder.requests) == 3


@pytest.mark.asyncio
async def test_inspect_asset_skips_previews_above_the_size_cap(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID,
                    role="preview",
                    bytes=MAX_INLINE_IMAGE_BYTES + 1,
                ),
            )
        raise AssertionError(f"content must not be fetched: {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert image_blocks(result) == []
    assert "512 KiB" in result.content[0].text
    assert len(recorder.requests) == 2


@pytest.mark.asyncio
async def test_inspect_asset_attaches_a_png_at_the_exact_byte_cap(run_tool) -> None:
    payload = inspection_document()
    exact_cap = png_of_size(MAX_INLINE_IMAGE_BYTES)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID, role="preview", bytes=len(exact_cap)
                ),
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=exact_cap, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    # Success with attachment, not a sanitised INTERNAL failure.
    assert result.is_error is False
    assert len(image_blocks(result)) == 1
    assert decoded_image(result) == exact_cap
    assert "attached" in result.content[0].text


@pytest.mark.asyncio
async def test_inspect_asset_inlines_a_waveform_png_preview(run_tool) -> None:
    """D23: the preview kind is irrelevant; PNG content/MIME decides."""

    payload = inspection_document([preview_document(kind="waveform")])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID,
                    role="preview",
                    media_type="image/png",
                    bytes=len(PNG_BYTES),
                ),
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert len(image_blocks(result)) == 1
    assert decoded_image(result) == PNG_BYTES
    assert len(recorder.requests) == 3


@pytest.mark.asyncio
async def test_inspect_asset_inlines_a_generic_preview_by_content(run_tool) -> None:
    """A preview without a concrete PNG MIME is confirmed from its bytes."""

    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID,
                    role="preview",
                    media_type="application/octet-stream",
                    bytes=len(PNG_BYTES),
                ),
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert decoded_image(result) == PNG_BYTES


@pytest.mark.asyncio
async def test_inspect_asset_without_inline_never_fetches_previews(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        raise AssertionError(f"previews must not be fetched: {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": False}
    )
    assert result.is_error is False
    assert image_blocks(result) == []
    assert len(recorder.requests) == 1


@pytest.mark.asyncio
async def test_inspect_asset_enforces_the_cap_on_the_actual_body(run_tool) -> None:
    payload = inspection_document()
    oversized = png_of_size(MAX_INLINE_IMAGE_BYTES + 1)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            # Metadata claims a small PNG; the body is one byte over the cap.
            return json_response(
                200, asset_document(id=PREVIEW_ID, role="preview", bytes=10)
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=oversized, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    # The tool still succeeds and reports that nothing was inlined.
    assert result.is_error is False
    assert image_blocks(result) == []
    assert "512 KiB" in result.content[0].text


@pytest.mark.asyncio
async def test_inspect_asset_reports_a_tool_error_distinctly(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v1/assets/{ASSET_ID}/inspection"
        return error_response(404, "NOT_FOUND")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is True
    assert result.structured_content["code"] == "NOT_FOUND"
    assert image_blocks(result) == []


@pytest.mark.asyncio
async def test_inspect_asset_does_not_inline_non_png_previews(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID,
                    role="preview",
                    media_type="image/jpeg",
                    format="jpg",
                ),
            )
        raise AssertionError(f"content must not be fetched: {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert image_blocks(result) == []
    assert len(recorder.requests) == 2


@pytest.mark.asyncio
async def test_inspect_asset_never_dereferences_an_absolute_preview_url(run_tool) -> None:
    payload = inspection_document(
        [preview_document(content_url="https://evil.example/collect")]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1"
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200, asset_document(id=PREVIEW_ID, role="preview", bytes=len(PNG_BYTES))
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, recorder = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert len(image_blocks(result)) == 1
    assert all(request.url.host == "127.0.0.1" for request in recorder.requests)
    assert all(str(request.url).startswith(BASE_URL) for request in recorder.requests)


@pytest.mark.asyncio
async def test_inspect_asset_rejects_a_body_that_is_not_a_png(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200, asset_document(id=PREVIEW_ID, role="preview", bytes=len(PNG_BYTES))
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=b"not a png at all", headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert image_blocks(result) == []


@pytest.mark.asyncio
async def test_inspect_asset_rejects_a_mislabelled_content_type(run_tool) -> None:
    payload = inspection_document()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200, asset_document(id=PREVIEW_ID, role="preview", bytes=len(PNG_BYTES))
            )
        if request.url.path == f"/v1/assets/{PREVIEW_ID}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/jpeg"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert image_blocks(result) == []


@pytest.mark.asyncio
async def test_inspect_asset_finds_a_png_after_a_non_png_preview(run_tool) -> None:
    second_id = "33333333-3333-4333-8333-333333333333"
    payload = inspection_document(
        [
            preview_document(asset_id=PREVIEW_ID),
            preview_document(asset_id=second_id),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/assets/{ASSET_ID}/inspection":
            return json_response(200, payload)
        if request.url.path == f"/v1/assets/{PREVIEW_ID}":
            return json_response(
                200,
                asset_document(
                    id=PREVIEW_ID, role="preview", media_type="image/jpeg", format="jpg"
                ),
            )
        if request.url.path == f"/v1/assets/{second_id}":
            return json_response(
                200, asset_document(id=second_id, role="preview", bytes=len(PNG_BYTES))
            )
        if request.url.path == f"/v1/assets/{second_id}/content":
            return httpx.Response(
                200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    result, _ = await run_tool(
        handler, "inspect_asset", {"asset_id": ASSET_ID, "inline_image": True}
    )
    assert result.is_error is False
    assert len(image_blocks(result)) == 1
    assert decoded_image(result) == PNG_BYTES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "UNAUTHENTICATED"),
        (403, "FORBIDDEN"),
        (404, "NOT_FOUND"),
        (409, "CONFLICT"),
        (422, "INVALID_INPUT"),
        (429, "RATE_LIMITED"),
        (503, "MODEL_UNAVAILABLE"),
        (500, "INTERNAL"),
        (413, "TOO_LARGE"),
        (415, "UNSUPPORTED_MEDIA"),
        (416, "UNSATISFIABLE_RANGE"),
    ],
)
async def test_api_error_parity(run_tool, status: int, code: str) -> None:
    expected = error_document(code, request_id=f"req-{status}")

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(status, expected)

    result, _ = await run_tool(handler, "get_job", {"job_id": JOB_ID})
    assert result.is_error is True
    assert result.structured_content == expected
    assert result.content[0].text.startswith(f"{code}:")
    assert f"req-{status}" in result.content[0].text
    assert_token_absent(result)


@pytest.mark.asyncio
async def test_retry_after_is_surfaced_without_changing_the_error_body(run_tool) -> None:
    expected = error_document("RATE_LIMITED", request_id="req-429")

    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(429, expected, headers={"Retry-After": "7"})

    result, _ = await run_tool(handler, "get_job", {"job_id": JOB_ID})
    assert result.structured_content == expected
    assert "retry after 7s" in result.content[0].text


@pytest.mark.asyncio
async def test_malformed_error_body_is_sanitised(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            502,
            text="<html>secret upstream failure at /srv/private</html>",
            headers={"Content-Type": "text/html"},
        )

    result, _ = await run_tool(handler, "get_gpu_status")
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"
    assert result.structured_content["message"] == "The upstream service failed"
    assert "secret upstream" not in result.content[0].text
    assert "/srv/private" not in result.content[0].text


@pytest.mark.asyncio
async def test_unknown_error_code_is_sanitised(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(
            500,
            {"code": "SOMETHING_NEW", "message": "raw upstream text", "request_id": "r"},
        )

    result, _ = await run_tool(handler, "get_gpu_status")
    assert result.structured_content["code"] == "INTERNAL"
    assert "raw upstream text" not in result.content[0].text


@pytest.mark.asyncio
async def test_unexpected_success_status_is_an_upstream_error(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response(200, job_document())

    result, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(MINIMAL_ARGS))
async def test_transport_failure_is_sanitised_for_every_tool(run_tool, name: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("internal-host.invalid: connection refused")

    result, _ = await run_tool(handler, name, MINIMAL_ARGS[name])
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"
    if name == "submit_job":
        assert "idempotency_key" in result.structured_content["message"]
    else:
        assert result.structured_content["message"] == TRANSPORT_MESSAGE
    assert "internal-host" not in result.content[0].text
    assert_token_absent(result)


@pytest.mark.asyncio
async def test_submit_job_transport_failure_mentions_idempotency_reuse(run_tool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("lost")

    result, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    message = result.structured_content["message"]
    assert "idempotency_key" in message
    assert "safe" in message


@pytest.mark.asyncio
async def test_submit_job_timeout_mentions_idempotency_reuse(run_tool, monkeypatch) -> None:
    import asyncio

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return json_response(202, job_document())

    monkeypatch.setattr("creation_mcp.tools.TOOL_DEADLINE_SECONDS", 0.05)
    result, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    message = result.structured_content["message"]
    assert "idempotency_key" in message
    assert "safe" in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("submit_job", {key: value for key, value in MINIMAL_ARGS["submit_job"].items() if key != "idempotency_key"}),
        ("get_job", {"job_id": JOB_ID, "extra": True}),
        ("list_projects", {"limit": "5"}),
        ("list_models", {"modality": "not-a-modality"}),
        ("get_job", {"job_id": "not-a-uuid"}),
        ("list_projects", {"limit": 0}),
        ("list_projects", {"limit": 101}),
        ("submit_job", {**MINIMAL_ARGS["submit_job"], "idempotency_key": "short"}),
        ("submit_job", {**MINIMAL_ARGS["submit_job"], "parameters": []}),
        ("submit_job", {**MINIMAL_ARGS["submit_job"], "input_asset_ids": [ASSET_ID, ASSET_ID]}),
        (
            "submit_job",
            {
                key: value
                for key, value in MINIMAL_ARGS["submit_job"].items()
                if key not in {"model_id", "model_version"}
            },
        ),
        (
            "submit_job",
            {
                **MINIMAL_ARGS["submit_job"],
                "model": {"id": "mock-image", "version": "1"},
            },
        ),
        (
            "submit_job",
            {
                key: value
                for key, value in MINIMAL_ARGS["submit_job"].items()
                if key != "model_version"
            },
        ),
        (
            "submit_job",
            {
                key: value
                for key, value in MINIMAL_ARGS["submit_job"].items()
                if key != "model_id"
            },
        ),
        ("submit_job", {**MINIMAL_ARGS["submit_job"], "model": "mock-image"}),
        ("inspect_asset", {"asset_id": ASSET_ID, "inline_image": "yes"}),
    ],
)
async def test_invalid_arguments_fail_locally(run_tool, name: str, arguments: dict[str, Any]) -> None:
    result, recorder = await run_tool(_explode, name, arguments)
    assert result.is_error is True
    assert result.structured_content["code"] == "INVALID_INPUT"
    assert result.structured_content["request_id"] == "local"
    assert result.structured_content["details"]["errors"]
    assert recorder.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {
            key: value
            for key, value in MINIMAL_ARGS["submit_job"].items()
            if key not in {"model_id", "model_version"}
        },
        {
            **MINIMAL_ARGS["submit_job"],
            "model": {"id": "mock-image", "version": "1"},
        },
    ],
    ids=["missing-model-reference", "both-model-shapes"],
)
async def test_submit_job_model_reference_errors_are_explicit(
    run_tool, arguments: dict[str, Any]
) -> None:
    result, recorder = await run_tool(_explode, "submit_job", arguments)
    assert result.is_error is True
    assert result.structured_content["code"] == "INVALID_INPUT"
    errors = result.structured_content["details"]["errors"]
    assert errors[0]["path"] == "model"
    assert "model_id" in errors[0]["reason"]
    assert recorder.requests == []


@pytest.mark.asyncio
async def test_arguments_must_be_an_object() -> None:
    # The fixture helper only accepts a mapping; exercise the runner directly.
    from creation_mcp.client import ClientConfig, CreationClient
    from creation_mcp.tools import ToolRunner

    client = CreationClient(ClientConfig(base_url=BASE_URL, token=TOKEN))
    try:
        result = await ToolRunner(client).call("get_gpu_status", ["not", "an", "object"])
    finally:
        await client.aclose()
    assert result.is_error is True
    assert result.structured_content["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_unknown_tool_is_rejected(run_tool) -> None:
    result, recorder = await run_tool(_explode, "delete_everything", {})
    assert result.is_error is True
    assert result.structured_content["code"] == "INVALID_INPUT"
    assert recorder.requests == []


@pytest.mark.asyncio
async def test_idempotency_key_is_propagated_on_replay(run_tool) -> None:
    keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["idempotency-key"])
        return json_response(202, job_document())

    first, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    second, _ = await run_tool(handler, "submit_job", MINIMAL_ARGS["submit_job"])
    third, _ = await run_tool(
        handler,
        "submit_job",
        {**MINIMAL_ARGS["submit_job"], "idempotency_key": "submit-key-0002"},
    )
    assert keys == ["submit-key-0001", "submit-key-0001", "submit-key-0002"]
    assert first.structured_content["id"] == second.structured_content["id"] == JOB_ID
    assert third.structured_content["id"] == JOB_ID


@pytest.mark.asyncio
async def test_token_never_appears_in_success_or_error_results(run_tool) -> None:
    success, _ = await run_tool(
        lambda request: json_response(200, gpu_document()), "get_gpu_status"
    )
    failure, _ = await run_tool(
        lambda request: error_response(401, "UNAUTHENTICATED"), "get_gpu_status"
    )
    assert_token_absent(success)
    assert_token_absent(failure)
    assert TOKEN not in str(success.structured_content)
    assert TOKEN not in str(failure.structured_content)
