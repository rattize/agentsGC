"""HMAC-signed keyset pagination cursors.

Cursors carry the ordering key and the query scope, are integrity protected,
and are re-validated against the caller's authorisation on every request.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any


class InvalidCursor(ValueError):
    """The cursor is malformed, tampered with, or out of scope."""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(secret: bytes, payload: bytes) -> bytes:
    return hmac.new(secret, payload, hashlib.sha256).digest()[:16]


def encode(secret: bytes, payload: Mapping[str, Any]) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"{_b64encode(body)}.{_b64encode(_sign(secret, body))}"


def decode(secret: bytes, cursor: str, *, scope: Mapping[str, Any]) -> dict[str, Any]:
    try:
        body_b64, signature_b64 = cursor.split(".", 1)
        body = _b64decode(body_b64)
        signature = _b64decode(signature_b64)
    except (ValueError, TypeError) as exc:
        raise InvalidCursor("malformed cursor") from exc
    if not hmac.compare_digest(signature, _sign(secret, body)):
        raise InvalidCursor("cursor signature mismatch")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise InvalidCursor("cursor payload is not JSON") from exc
    if not isinstance(payload, dict):
        raise InvalidCursor("cursor payload must be an object")
    for key, expected in scope.items():
        if payload.get(key) != expected:
            raise InvalidCursor("cursor scope mismatch")
    return payload


def decode_limit(cursor: str | None, *, secret: bytes, scope: Mapping[str, Any]) -> dict[str, Any] | None:
    if cursor is None:
        return None
    return decode(secret, cursor, scope=scope)
