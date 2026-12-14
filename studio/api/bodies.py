"""Request body parsing with strict contract validation."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request

from studio.api.errors import ApiError
from studio.core import schema


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite number {value} is not allowed")


async def read_json(request: Request, definition: str, *, limit: int) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("application/json"):
        raise ApiError(415, "UNSUPPORTED_MEDIA", "Expected an application/json body")
    raw = await request.body()
    if len(raw) > limit:
        raise ApiError(413, "TOO_LARGE", "The request body is too large")
    try:
        value = json.loads(raw, parse_constant=_reject_constant)
    except ValueError:
        raise ApiError(400, "INVALID_INPUT", "The request body is not valid JSON") from None
    if not isinstance(value, dict):
        raise ApiError(422, "INVALID_INPUT", "The request body must be a JSON object")
    try:
        schema.validate(definition, value)
    except Exception as exc:  # jsonschema.ValidationError
        raise ApiError(
            422,
            "INVALID_INPUT",
            "The request is not valid",
            details={"errors": [schema.summarise(exc)]},
        ) from None
    return value
