"""MCP tool definitions and REST request/response shaping.

Tool names and bindings follow ``contracts/interfaces/mcp-tools.json``.  The
argument schemas mirror the OpenAPI path, query and body parameters.  Successful
API documents are returned verbatim in ``structuredContent`` together with a
short human summary; failures use the structured API ``Error`` object.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

import mcp_types as types

from creation_mcp.client import TOOL_DEADLINE_SECONDS, CreationClient
from creation_mcp.errors import (
    ToolError,
    internal_error,
    invalid_argument,
    upstream_timeout,
)

logger = logging.getLogger("creation_mcp.tools")

MODEL_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._+-]*$"
PROJECT_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
TAG_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
IDEMPOTENCY_PATTERN = r"^[A-Za-z0-9._-]{8,128}$"
UUID_PATTERN = (
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
MODALITIES = (
    "audio",
    "image",
    "mesh",
    "voxel",
    "video",
    "motion",
    "voice",
    "conversion",
)
JOB_STATES = (
    "QUEUED",
    "PREPARING",
    "LOADING",
    "RUNNING",
    "POST_PROCESSING",
    "CANCELLING",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    "INTERRUPTED",
)
PRIORITIES = ("normal", "interactive")

MAX_INLINE_IMAGE_BYTES = 512 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_MODEL_ID = {"type": "string", "pattern": MODEL_ID_PATTERN}
_VERSION = {
    "type": "string",
    "minLength": 1,
    "maxLength": 128,
    "pattern": VERSION_PATTERN,
}
_PROJECT_ID = {"type": "string", "pattern": PROJECT_ID_PATTERN}
_ASSET_ID = {"type": "string", "format": "uuid", "pattern": UUID_PATTERN}
_JOB_ID = {"type": "string", "format": "uuid", "pattern": UUID_PATTERN}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "default": 25}
_CURSOR = {"type": "string", "maxLength": 1024}
_MODALITY = {"type": "string", "enum": list(MODALITIES)}
_STATE = {"type": "string", "enum": list(JOB_STATES)}
_TAG = {"type": "string", "pattern": TAG_PATTERN}
_PRIORITY = {"type": "string", "enum": list(PRIORITIES), "default": "normal"}

# D23: submit_job accepts exactly one model reference shape.  The alternative is
# published in the tool schema so MCP hosts can validate it before calling; the
# runtime repeats the check because hosts are not required to validate.
_MODEL_REFERENCE_CHOICE: Mapping[str, Any] = {
    "description": (
        "Provide exactly one model reference: either model: {id, version} or "
        "the model_id + model_version pair. Supplying both or neither is invalid."
    ),
    "oneOf": [
        {
            "required": ["model"],
            "not": {
                "anyOf": [
                    {"required": ["model_id"]},
                    {"required": ["model_version"]},
                ]
            },
        },
        {
            "required": ["model_id", "model_version"],
            "not": {"required": ["model"]},
        },
    ],
}

_READ_ONLY = types.ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def _tool(
    name: str,
    description: str,
    properties: Mapping[str, Any] | None = None,
    required: Sequence[str] = (),
    *,
    annotations: types.ToolAnnotations | None = _READ_ONLY,
    extra: Mapping[str, Any] | None = None,
) -> types.Tool:
    schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "properties": dict(properties or {}),
    }
    if required:
        schema["required"] = list(required)
    if extra:
        schema.update(extra)
    return types.Tool(
        name=name,
        description=description,
        inputSchema=schema,
        annotations=annotations,
    )


TOOLS: tuple[types.Tool, ...] = (
    _tool(
        "list_projects",
        "List the projects this principal may access.",
        {"limit": _LIMIT, "cursor": _CURSOR},
    ),
    _tool(
        "list_models",
        "List registered generation models, optionally filtered by modality. "
        "Use get_model for the input schema and resource requirements.",
        {"modality": _MODALITY, "limit": _LIMIT, "cursor": _CURSOR},
    ),
    _tool(
        "get_model",
        "Get one model version: capability, installation and availability, "
        "input JSON Schema, resources and output formats.",
        {"model_id": _MODEL_ID, "version": _VERSION},
        ("model_id", "version"),
    ),
    _tool(
        "get_gpu_status",
        "Get the current GPU state, memory, temperature and active job.",
    ),
    _tool(
        "submit_job",
        "Submit a generation job. The API accepts it with HTTP 202 and returns "
        "the Job immediately; poll get_job for progress. idempotency_key is "
        "required: reuse the same key when retrying an uncertain submit.",
        {
            "project_id": _PROJECT_ID,
            "model": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "version"],
                "properties": {"id": _MODEL_ID, "version": _VERSION},
                "description": "Model reference, same shape as JobSubmit.model.",
            },
            "model_id": _MODEL_ID,
            "model_version": _VERSION,
            "parameters": {"type": "object"},
            "input_asset_ids": {
                "type": "array",
                "items": _ASSET_ID,
                "uniqueItems": True,
                "maxItems": 8,
            },
            "priority": _PRIORITY,
            "idempotency_key": {
                "type": "string",
                "pattern": IDEMPOTENCY_PATTERN,
                "description": "Stable key for this submission, 8-128 characters.",
            },
        },
        (
            "project_id",
            "parameters",
            "idempotency_key",
        ),
        annotations=types.ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
        extra=_MODEL_REFERENCE_CHOICE,
    ),
    _tool(
        "get_job",
        "Get one job, including state, progress, wait_reason, error and artifacts.",
        {"job_id": _JOB_ID},
        ("job_id",),
    ),
    _tool(
        "list_jobs",
        "List jobs in a project, optionally filtered by state.",
        {
            "project_id": _PROJECT_ID,
            "state": _STATE,
            "limit": _LIMIT,
            "cursor": _CURSOR,
        },
        ("project_id",),
    ),
    _tool(
        "cancel_job",
        "Request cancellation of a job. The returned Job may still be CANCELLING; "
        "poll get_job until it reaches a terminal state.",
        {"job_id": _JOB_ID},
        ("job_id",),
        annotations=types.ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        ),
    ),
    _tool(
        "list_assets",
        "List assets in a project, optionally filtered by modality or tag.",
        {
            "project_id": _PROJECT_ID,
            "modality": _MODALITY,
            "tag": _TAG,
            "limit": _LIMIT,
            "cursor": _CURSOR,
        },
        ("project_id",),
    ),
    _tool(
        "get_asset",
        "Get one asset's metadata, including media type, size and SHA-256.",
        {"asset_id": _ASSET_ID},
        ("asset_id",),
    ),
    _tool(
        "inspect_asset",
        "Get an asset's inspection metadata and relative preview URLs. With "
        "inline_image=true, the first PNG preview up to 512 KiB is attached as "
        "image content; larger previews are returned as URLs only.",
        {
            "asset_id": _ASSET_ID,
            "inline_image": {"type": "boolean", "default": False},
        },
        ("asset_id",),
    ),
    _tool(
        "export_asset",
        "Return a relative download URL for an asset together with media_type, "
        "bytes and sha256. This tool never writes local files and accepts no "
        "destination path.",
        {"asset_id": _ASSET_ID},
        ("asset_id",),
    ),
)

TOOL_NAMES: tuple[str, ...] = tuple(tool.name for tool in TOOLS)
_TOOL_BY_NAME: dict[str, types.Tool] = {tool.name: tool for tool in TOOLS}


class _Missing:
    pass


_MISSING = _Missing()


class Arguments:
    """Minimal validator that mirrors the OpenAPI parameter constraints."""

    def __init__(self, raw: Any) -> None:
        if raw is None:
            raw = {}
        if not isinstance(raw, Mapping):
            raise invalid_argument("", "arguments must be an object")
        self._raw: dict[str, Any] = dict(raw)
        self._seen: set[str] = set()

    def _get(self, name: str, required: bool) -> Any:
        self._seen.add(name)
        if name not in self._raw:
            if required:
                raise invalid_argument(name, "is required")
            return _MISSING
        return self._raw[name]

    def string(
        self,
        name: str,
        *,
        required: bool = False,
        pattern: str | None = None,
        min_length: int = 0,
        max_length: int | None = None,
        enum: Sequence[str] | None = None,
    ) -> str | None:
        value = self._get(name, required)
        if value is _MISSING:
            return None
        if not isinstance(value, str):
            raise invalid_argument(name, "must be a string")
        if len(value) < min_length:
            raise invalid_argument(name, "is too short")
        if max_length is not None and len(value) > max_length:
            raise invalid_argument(name, "is too long")
        if enum is not None and value not in enum:
            raise invalid_argument(name, "must be one of: " + ", ".join(enum))
        if pattern is not None and re.fullmatch(pattern, value) is None:
            raise invalid_argument(name, "is not valid")
        return value

    def integer(
        self,
        name: str,
        *,
        required: bool = False,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int | None:
        value = self._get(name, required)
        if value is _MISSING:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise invalid_argument(name, "must be an integer")
        if minimum is not None and value < minimum:
            raise invalid_argument(name, "is below the minimum")
        if maximum is not None and value > maximum:
            raise invalid_argument(name, "is above the maximum")
        return value

    def boolean(self, name: str, *, required: bool = False) -> bool | None:
        value = self._get(name, required)
        if value is _MISSING:
            return None
        if not isinstance(value, bool):
            raise invalid_argument(name, "must be a boolean")
        return value

    def object(self, name: str, *, required: bool = False) -> dict[str, Any] | None:
        value = self._get(name, required)
        if value is _MISSING:
            return None
        if not isinstance(value, Mapping):
            raise invalid_argument(name, "must be an object")
        return dict(value)

    def string_list(
        self,
        name: str,
        *,
        required: bool = False,
        max_items: int | None = None,
        pattern: str | None = None,
        unique: bool = False,
    ) -> list[str] | None:
        value = self._get(name, required)
        if value is _MISSING:
            return None
        if not isinstance(value, list):
            raise invalid_argument(name, "must be an array")
        if max_items is not None and len(value) > max_items:
            raise invalid_argument(name, "has too many items")
        items: list[str] = []
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise invalid_argument(f"{name}/{index}", "must be a string")
            if pattern is not None and re.fullmatch(pattern, item) is None:
                raise invalid_argument(f"{name}/{index}", "is not valid")
            items.append(item)
        if unique and len(set(items)) != len(items):
            raise invalid_argument(name, "must not contain duplicates")
        return items

    def finish(self) -> None:
        extra = sorted(set(self._raw) - self._seen)
        if extra:
            raise invalid_argument(extra[0], "is not allowed")


@dataclass
class ToolOutcome:
    data: dict[str, Any]
    summary: str
    content: list[types.ContentBlock] = field(default_factory=list)


Handler = Callable[[Arguments], Awaitable[ToolOutcome]]


class ToolRunner:
    """Dispatch MCP tool calls to the Creation REST API."""

    def __init__(self, client: CreationClient) -> None:
        self._client = client
        self._handlers: dict[str, Handler] = {
            "list_projects": self._list_projects,
            "list_models": self._list_models,
            "get_model": self._get_model,
            "get_gpu_status": self._get_gpu_status,
            "submit_job": self._submit_job,
            "get_job": self._get_job,
            "list_jobs": self._list_jobs,
            "cancel_job": self._cancel_job,
            "list_assets": self._list_assets,
            "get_asset": self._get_asset,
            "inspect_asset": self._inspect_asset,
            "export_asset": self._export_asset,
        }

    async def call(self, name: str, arguments: Any) -> types.CallToolResult:
        handler = self._handlers.get(name)
        tool = _TOOL_BY_NAME.get(name)
        if handler is None or tool is None:
            return invalid_argument("name", "unknown tool").to_result()
        if isinstance(arguments, Mapping):
            allowed = set(tool.input_schema.get("properties", {}))
            extra = sorted(set(arguments) - allowed)
            if extra:
                return invalid_argument(extra[0], "is not allowed").to_result()
        try:
            args = Arguments(arguments)
            async with asyncio.timeout(TOOL_DEADLINE_SECONDS):
                outcome = await handler(args)
                args.finish()
        except ToolError as error:
            return error.to_result()
        except TimeoutError:
            return upstream_timeout(uncertain=name == "submit_job").to_result()
        except Exception as exc:  # pragma: no cover - defensive boundary
            logger.error("tool %s failed with %s", name, type(exc).__name__)
            return internal_error().to_result()
        content: list[types.ContentBlock] = [
            types.TextContent(type="text", text=outcome.summary),
            *outcome.content,
        ]
        return types.CallToolResult(
            content=content,
            structuredContent=outcome.data,
            isError=False,
        )

    # -- reads ----------------------------------------------------------

    async def _list_projects(self, args: Arguments) -> ToolOutcome:
        limit = args.integer("limit", minimum=1, maximum=100)
        cursor = args.string("cursor", max_length=1024)
        data = await self._client.get_json(
            "/v1/projects", tool="list_projects", params={"limit": limit, "cursor": cursor}
        )
        return ToolOutcome(data, _page_summary("project", data))

    async def _list_models(self, args: Arguments) -> ToolOutcome:
        modality = args.string("modality", enum=MODALITIES)
        limit = args.integer("limit", minimum=1, maximum=100)
        cursor = args.string("cursor", max_length=1024)
        data = await self._client.get_json(
            "/v1/models",
            tool="list_models",
            params={"modality": modality, "limit": limit, "cursor": cursor},
        )
        return ToolOutcome(data, _page_summary("model", data))

    async def _get_model(self, args: Arguments) -> ToolOutcome:
        model_id = _require(args.string("model_id", required=True, pattern=MODEL_ID_PATTERN))
        version = _require(
            args.string(
                "version", required=True, min_length=1, max_length=128, pattern=VERSION_PATTERN
            )
        )
        data = await self._client.get_json(
            f"/v1/models/{model_id}/{version}", tool="get_model"
        )
        summary = (
            f"{data.get('id')}@{data.get('version')} is "
            f"{data.get('availability')} ({data.get('modality')})"
        )
        return ToolOutcome(data, summary)

    async def _get_gpu_status(self, args: Arguments) -> ToolOutcome:
        data = await self._client.get_json("/v1/gpu", tool="get_gpu_status")
        summary = f"GPU {data.get('state')}"
        if data.get("free_mib") is not None and data.get("total_mib") is not None:
            summary += f", {data.get('free_mib')} of {data.get('total_mib')} MiB free"
        return ToolOutcome(data, summary)

    async def _submit_job(self, args: Arguments) -> ToolOutcome:
        project_id = _require(
            args.string("project_id", required=True, pattern=PROJECT_ID_PATTERN)
        )
        model_id, model_version = _model_reference(args)
        parameters = _require(args.object("parameters", required=True))
        input_asset_ids = args.string_list(
            "input_asset_ids", max_items=8, pattern=UUID_PATTERN, unique=True
        )
        priority = args.string("priority", enum=PRIORITIES)
        idempotency_key = _require(
            args.string("idempotency_key", required=True, pattern=IDEMPOTENCY_PATTERN)
        )
        body: dict[str, Any] = {
            "project_id": project_id,
            "model": {"id": model_id, "version": model_version},
            "parameters": parameters,
        }
        if input_asset_ids is not None:
            body["input_asset_ids"] = input_asset_ids
        if priority is not None:
            body["priority"] = priority
        data = await self._client.post_json(
            "/v1/jobs",
            tool="submit_job",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
            expected=(202,),
            uncertain=True,
        )
        return ToolOutcome(data, _job_summary("Accepted", data))

    async def _get_job(self, args: Arguments) -> ToolOutcome:
        job_id = _require(args.string("job_id", required=True, pattern=UUID_PATTERN))
        data = await self._client.get_json(f"/v1/jobs/{job_id}", tool="get_job")
        return ToolOutcome(data, _job_summary("Job", data))

    async def _list_jobs(self, args: Arguments) -> ToolOutcome:
        project_id = _require(
            args.string("project_id", required=True, pattern=PROJECT_ID_PATTERN)
        )
        state = args.string("state", enum=JOB_STATES)
        limit = args.integer("limit", minimum=1, maximum=100)
        cursor = args.string("cursor", max_length=1024)
        data = await self._client.get_json(
            "/v1/jobs",
            tool="list_jobs",
            params={
                "project_id": project_id,
                "state": state,
                "limit": limit,
                "cursor": cursor,
            },
        )
        return ToolOutcome(data, _page_summary("job", data))

    async def _cancel_job(self, args: Arguments) -> ToolOutcome:
        job_id = _require(args.string("job_id", required=True, pattern=UUID_PATTERN))
        data = await self._client.post_json(
            f"/v1/jobs/{job_id}/cancel", tool="cancel_job"
        )
        return ToolOutcome(data, _job_summary("Cancel requested for", data))

    async def _list_assets(self, args: Arguments) -> ToolOutcome:
        project_id = _require(
            args.string("project_id", required=True, pattern=PROJECT_ID_PATTERN)
        )
        modality = args.string("modality", enum=MODALITIES)
        tag = args.string("tag", pattern=TAG_PATTERN)
        limit = args.integer("limit", minimum=1, maximum=100)
        cursor = args.string("cursor", max_length=1024)
        data = await self._client.get_json(
            "/v1/assets",
            tool="list_assets",
            params={
                "project_id": project_id,
                "modality": modality,
                "tag": tag,
                "limit": limit,
                "cursor": cursor,
            },
        )
        return ToolOutcome(data, _page_summary("asset", data))

    async def _get_asset(self, args: Arguments) -> ToolOutcome:
        asset_id = _require(args.string("asset_id", required=True, pattern=UUID_PATTERN))
        data = await self._client.get_json(f"/v1/assets/{asset_id}", tool="get_asset")
        return ToolOutcome(data, _asset_summary(data))

    async def _inspect_asset(self, args: Arguments) -> ToolOutcome:
        asset_id = _require(args.string("asset_id", required=True, pattern=UUID_PATTERN))
        inline = args.boolean("inline_image") or False
        data = await self._client.get_json(
            f"/v1/assets/{asset_id}/inspection", tool="inspect_asset"
        )
        previews = data.get("previews")
        count = len(previews) if isinstance(previews, list) else 0
        summary = f"Asset {asset_id}: {count} preview(s)"
        extra: list[types.ContentBlock] = []
        if inline:
            image = await self._inline_image(data)
            if image is not None:
                extra.append(image)
                summary += "; first PNG preview attached"
            else:
                summary += "; no PNG preview within the 512 KiB inline limit"
        return ToolOutcome(data, summary, extra)

    async def _export_asset(self, args: Arguments) -> ToolOutcome:
        asset_id = _require(args.string("asset_id", required=True, pattern=UUID_PATTERN))
        metadata = await self._client.get_json(
            f"/v1/assets/{asset_id}", tool="export_asset"
        )
        await self._client.verify_readable(
            f"/v1/assets/{asset_id}/content", tool="export_asset"
        )
        data = {
            "asset_id": asset_id,
            "download_url": f"/v1/assets/{asset_id}/content?download=true",
            "media_type": metadata.get("media_type"),
            "bytes": metadata.get("bytes"),
            "sha256": metadata.get("sha256"),
        }
        summary = (
            f"Asset {asset_id}: {data['media_type']}, {data['bytes']} bytes; "
            f"download {data['download_url']}"
        )
        return ToolOutcome(data, summary)

    # -- helpers --------------------------------------------------------

    async def _inline_image(
        self, inspection: Mapping[str, Any]
    ) -> types.ImageContent | None:
        """Return the first preview that is a PNG within the inline cap.

        Selection follows D23: the preview ``kind`` is not used.  A preview is
        a candidate when its declared media type is PNG (or unspecified /
        generic) and its declared size is within the cap; the bytes are then
        fetched with a hard limit and accepted only when both the response
        media type and the PNG signature agree.
        """

        previews = inspection.get("previews")
        if not isinstance(previews, list):
            return None
        for preview in previews:
            if not isinstance(preview, Mapping):
                continue
            preview_id = preview.get("asset_id")
            if not isinstance(preview_id, str) or re.fullmatch(UUID_PATTERN, preview_id) is None:
                continue
            # The preview URL supplied by the API is not dereferenced: the path
            # is rebuilt from the validated asset id so an absolute or foreign
            # URL can never redirect the client to another host.
            metadata = await self._client.get_json(
                f"/v1/assets/{preview_id}", tool="inspect_asset"
            )
            size = metadata.get("bytes")
            if isinstance(size, bool) or not isinstance(size, int):
                continue
            if size <= 0 or size > MAX_INLINE_IMAGE_BYTES:
                continue
            declared = metadata.get("media_type")
            declared_type = (
                declared.split(";", 1)[0].strip().lower()
                if isinstance(declared, str)
                else ""
            )
            # A preview explicitly declared as another concrete type is never
            # downloaded; an unknown or generic type is confirmed by content.
            if declared_type not in ("", "image/png", "application/octet-stream"):
                continue
            payload = await self._client.get_bytes_limited(
                f"/v1/assets/{preview_id}/content",
                tool="inspect_asset",
                max_bytes=MAX_INLINE_IMAGE_BYTES,
            )
            if payload is None:
                continue
            content, media_type = payload
            if media_type and media_type != "image/png":
                continue
            if not content.startswith(PNG_MAGIC):
                continue
            return types.ImageContent(
                type="image",
                data=base64.b64encode(content).decode("ascii"),
                mimeType="image/png",
            )
        return None


def _require(value: str | None) -> str:
    assert value is not None
    return value


def _model_reference(args: Arguments) -> tuple[str, str]:
    """Resolve the JobSubmit-shaped ``model`` object or the flat aliases."""
    model = args.object("model")
    flat_id = args.string("model_id", pattern=MODEL_ID_PATTERN)
    flat_version = args.string(
        "model_version", min_length=1, max_length=128, pattern=VERSION_PATTERN
    )
    if model is not None:
        if flat_id is not None or flat_version is not None:
            raise invalid_argument(
                "model",
                "use either model or model_id + model_version, not both",
            )
        extra = sorted(set(model) - {"id", "version"})
        if extra:
            raise invalid_argument(f"model/{extra[0]}", "is not allowed")
        model_id = model.get("id")
        version = model.get("version")
        if not isinstance(model_id, str) or re.fullmatch(MODEL_ID_PATTERN, model_id) is None:
            raise invalid_argument("model/id", "is not valid")
        if (
            not isinstance(version, str)
            or not 1 <= len(version) <= 128
            or re.fullmatch(VERSION_PATTERN, version) is None
        ):
            raise invalid_argument("model/version", "is not valid")
        return model_id, version
    if flat_id is None or flat_version is None:
        raise invalid_argument(
            "model",
            "provide either model: {id, version} or model_id + model_version",
        )
    return flat_id, flat_version


def _page_summary(kind: str, data: Mapping[str, Any]) -> str:
    items = data.get("items")
    count = len(items) if isinstance(items, list) else 0
    summary = f"{count} {kind}{'' if count == 1 else 's'}"
    cursor = data.get("next_cursor")
    if isinstance(cursor, str) and cursor:
        summary += "; more results available with next_cursor"
    return summary


def _job_summary(prefix: str, data: Mapping[str, Any]) -> str:
    summary = f"{prefix} job {data.get('id')}: {data.get('state')}"
    progress = data.get("progress")
    if isinstance(progress, Mapping) and progress.get("percent") is not None:
        summary += f" ({progress.get('percent')}%)"
    reason = data.get("wait_reason")
    if isinstance(reason, str) and reason:
        summary += f", waiting: {reason}"
    return summary


def _asset_summary(data: Mapping[str, Any]) -> str:
    return (
        f"Asset {data.get('id')}: {data.get('media_type')}, "
        f"{data.get('bytes')} bytes"
    )


__all__ = [
    "MAX_INLINE_IMAGE_BYTES",
    "TOOL_NAMES",
    "TOOLS",
    "ToolRunner",
]
