"""Shared fixtures for the MCP server tests.

Every test is offline: HTTP is served by ``httpx.MockTransport`` except the
stdio tests, which start a tiny loopback HTTP server.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterable
from typing import Any

import httpx
import pytest

from creation_mcp.client import ClientConfig, CreationClient
from creation_mcp.tools import PNG_MAGIC, ToolRunner

TOKEN = "test-token-0123456789abcdef-0001"
BASE_URL = "http://127.0.0.1:8767"

JOB_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ASSET_ID = "11111111-1111-4111-8111-111111111111"
PREVIEW_ID = "22222222-2222-4222-8222-222222222222"
SHA256 = "a" * 64
PNG_BYTES = PNG_MAGIC + b"\x00" * 32


def png_of_size(size: int) -> bytes:
    """Build a body with the real PNG signature and an exact byte length."""

    if size < len(PNG_MAGIC):
        raise ValueError("a PNG fixture must include the signature")
    return PNG_MAGIC + b"\x00" * (size - len(PNG_MAGIC))


def job_document(state: str = "QUEUED", **overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "id": JOB_ID,
        "project_id": "demo",
        "principal_id": "operator",
        "model": {"id": "mock-image", "version": "1"},
        "modality": "image",
        "revision": 0,
        "state": state,
        "mock": True,
        "priority": "normal",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "parameters": {"prompt": "a quiet test"},
        "input_asset_ids": [],
        "artifact_ids": [],
        "wait_reason": None,
        "progress": {"stage": "queued", "percent": None},
        "error": None,
    }
    document.update(overrides)
    return document


def asset_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "id": ASSET_ID,
        "project_id": "demo",
        "job_id": None,
        "created_at": "2026-01-01T00:00:00Z",
        "model": {"id": "mock-image", "version": "1"},
        "model_revision": None,
        "origin": "generated",
        "mock": True,
        "role": "source",
        "modality": "image",
        "prompt": "a quiet test",
        "seed": 0,
        "parameters": {},
        "format": "png",
        "media_type": "image/png",
        "bytes": len(PNG_BYTES),
        "sha256": SHA256,
        "parent_asset_ids": [],
        "tags": [],
        "filename": "image.png",
    }
    document.update(overrides)
    return document


def preview_document(**overrides: Any) -> dict[str, Any]:
    document = {
        "kind": "image",
        "asset_id": PREVIEW_ID,
        "content_url": f"/v1/assets/{PREVIEW_ID}/content",
    }
    document.update(overrides)
    return document


def inspection_document(previews: Iterable[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "asset_id": ASSET_ID,
        "metadata": {"width": 8, "height": 8},
        "previews": list(previews if previews is not None else [preview_document()]),
    }


def model_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "id": "mock-image",
        "version": "1",
        "name": "Mock Image",
        "backend_id": "mock",
        "modality": "image",
        "installation": "installed",
        "availability": "ready",
        "mock": True,
        "input_schema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {"prompt": {"type": "string"}},
            "additionalProperties": False,
        },
        "resources": {"lane": "gpu", "peak_vram_mib": 1024, "timeout_seconds": 120},
        "output_formats": ["png"],
        "license_url": None,
    }
    document.update(overrides)
    return document


def gpu_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "state": "IDLE",
        "simulated": True,
        "device_uuid": "fake-gpu-0000",
        "total_mib": 24576,
        "free_mib": 24000,
        "temperature_c": 50,
        "external_compute_count": 0,
        "observed_at": "2026-01-01T00:00:00Z",
        "active_job_id": None,
        "reason": None,
    }
    document.update(overrides)
    return document


def page(items: list[dict[str, Any]], next_cursor: str | None = None) -> dict[str, Any]:
    return {"items": items, "next_cursor": next_cursor}


def error_document(
    code: str,
    message: str = "The request is not valid",
    request_id: str = "req-1",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "code": code,
        "message": message,
        "request_id": request_id,
    }
    if details is not None:
        document["details"] = details
    return document


def json_response(status: int, payload: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=payload, headers=headers)


def error_response(
    status: int,
    code: str,
    *,
    message: str | None = None,
    request_id: str = "req-1",
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return json_response(
        status,
        error_document(code, message or _message_for(code), request_id, details),
        headers=headers,
    )


def _message_for(code: str) -> str:
    return {
        "INVALID_INPUT": "The request is not valid",
        "UNAUTHENTICATED": "Authentication required",
        "FORBIDDEN": "The requested operation is not permitted",
        "NOT_FOUND": "The requested resource was not found",
        "CONFLICT": "The request conflicts with the current state",
        "RATE_LIMITED": "Too many requests",
        "MODEL_UNAVAILABLE": "The requested model is unavailable",
    }.get(code, "Request failed")


Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


@pytest.fixture
def make_runner():
    async def factory(handler: Handler, *, token: str = TOKEN):
        recorder = Recorder(handler)
        client = CreationClient(
            ClientConfig(base_url=BASE_URL, token=token),
            transport=httpx.MockTransport(recorder),
        )
        return ToolRunner(client), client, recorder

    return factory


@pytest.fixture
def run_tool(make_runner):
    async def runner(handler: Handler, name: str, arguments: dict[str, Any] | None = None, *, token: str = TOKEN):
        tools, client, recorder = await make_runner(handler, token=token)
        try:
            result = await tools.call(name, arguments or {})
        finally:
            await client.aclose()
        return result, recorder

    return runner


def result_json(result: Any) -> str:
    """Serialize a call result the way it goes on the wire."""

    return result.model_dump_json(by_alias=True, exclude_none=False)


def assert_token_absent(result: Any, token: str = TOKEN) -> None:
    assert token not in result_json(result)


def decoded_image(result: Any) -> bytes:
    from mcp_types import ImageContent

    images = [block for block in result.content if isinstance(block, ImageContent)]
    assert len(images) == 1
    return base64.b64decode(images[0].data)


def image_blocks(result: Any) -> list[Any]:
    from mcp_types import ImageContent

    return [block for block in result.content if isinstance(block, ImageContent)]


def dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)
