"""Keyset pagination helpers shared by every list endpoint."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from studio.api.errors import ApiError
from studio.core import cursor as cursors


def encode(secret: bytes, **payload: Any) -> str:
    return cursors.encode(secret, payload)


def decode(
    secret: bytes, cursor: str | None, *, scope: Mapping[str, Any]
) -> dict[str, Any] | None:
    if cursor is None:
        return None
    try:
        return cursors.decode(secret, cursor, scope=scope)
    except cursors.InvalidCursor:
        raise ApiError(
            422, "INVALID_INPUT", "The cursor is not valid"
        ) from None


def limit(value: int, *, maximum: int = 100) -> int:
    if value < 1 or value > maximum:
        raise ApiError(422, "INVALID_INPUT", "limit is out of range")
    return value
