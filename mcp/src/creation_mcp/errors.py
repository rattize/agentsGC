"""Structured errors shared by the MCP server and its REST client.

The Creation API returns a single ``Error`` object for every failure:

    {"code": "...", "message": "...", "request_id": "...", "details": {...}}

MCP callers receive the same object as ``structuredContent`` with
``isError: true``.  Transport failures are mapped to a fixed, sanitised
``UPSTREAM_ERROR`` so that hostnames, paths, tokens and raw upstream text never
reach the model or the logs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

import mcp_types as types

# Values of ``ErrorCode`` in contracts/schemas/types.json.
ERROR_CODES: frozenset[str] = frozenset(
    {
        "INVALID_INPUT",
        "UNAUTHENTICATED",
        "FORBIDDEN",
        "NOT_FOUND",
        "CONFLICT",
        "IDEMPOTENCY_CONFLICT",
        "QUEUE_FULL",
        "RATE_LIMITED",
        "TOO_LARGE",
        "UNSUPPORTED_MEDIA",
        "UNSATISFIABLE_RANGE",
        "MODEL_UNAVAILABLE",
        "RESOURCE_WAIT_EXPIRED",
        "GPU_OOM",
        "TIMEOUT",
        "WORKER_CRASH",
        "UPSTREAM_ERROR",
        "UPSTREAM_UNKNOWN",
        "ARTIFACT_INVALID",
        "DISK_FULL",
        "CLEANUP_UNVERIFIED",
        "RESTARTED",
        "INTERNAL",
    }
)

# HTTP status to public error code, mirroring studio/api/errors.py.
STATUS_CODES: Mapping[int, str] = {
    400: "INVALID_INPUT",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "INVALID_INPUT",
    409: "CONFLICT",
    413: "TOO_LARGE",
    415: "UNSUPPORTED_MEDIA",
    416: "UNSATISFIABLE_RANGE",
    422: "INVALID_INPUT",
    429: "RATE_LIMITED",
    500: "INTERNAL",
    502: "UPSTREAM_ERROR",
    503: "MODEL_UNAVAILABLE",
    504: "TIMEOUT",
}

GENERIC_MESSAGES: Mapping[int, str] = {
    400: "The request could not be processed",
    401: "Authentication required",
    403: "The requested operation is not permitted",
    404: "The requested resource was not found",
    405: "The request method is not supported",
    409: "The request conflicts with the current state",
    413: "The request body is too large",
    415: "The request media type is not supported",
    416: "The requested range cannot be satisfied",
    422: "The request is not valid",
    429: "Too many requests",
    500: "Internal server error",
    502: "The upstream service failed",
    503: "The requested model is unavailable",
    504: "The upstream service timed out",
}

TRANSPORT_MESSAGE = "The Creation API could not be reached"
TRANSPORT_UNCERTAIN_MESSAGE = (
    "The Creation API could not be reached and the request may or may not have "
    "been accepted. Reusing the same idempotency_key is safe: a replay returns "
    "the original job instead of creating another one."
)
TIMEOUT_MESSAGE = "The Creation API did not respond in time"
TIMEOUT_UNCERTAIN_MESSAGE = (
    "The Creation API did not respond in time and the request may or may not "
    "have been accepted. Reusing the same idempotency_key is safe: a replay "
    "returns the original job instead of creating another one."
)
INTERNAL_MESSAGE = "The tool failed unexpectedly"


@dataclass
class ToolError(Exception):
    """A sanitised error that is safe to return to an MCP client."""

    code: str
    message: str
    request_id: str = "local"
    details: dict[str, Any] | None = None
    http_status: int | None = None
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.code not in ERROR_CODES:
            self.code = "INTERNAL"
        Exception.__init__(self, self.message)

    def payload(self) -> dict[str, Any]:
        """Return the contract-shaped ``Error`` object."""

        data: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "request_id": self.request_id,
        }
        if self.details:
            data["details"] = dict(self.details)
        return data

    def summary(self) -> str:
        summary = f"{self.code}: {self.message} (request_id: {self.request_id})"
        if self.retry_after_seconds is not None:
            summary += f"; retry after {self.retry_after_seconds}s"
        return summary

    def to_result(self) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=self.summary())],
            structuredContent=self.payload(),
            isError=True,
        )


def invalid_argument(path: str, reason: str) -> ToolError:
    """Build a local ``INVALID_INPUT`` error shaped like the API's 422."""

    return ToolError(
        "INVALID_INPUT",
        GENERIC_MESSAGES[422],
        request_id="local",
        details={"errors": [{"path": path, "reason": reason}]},
        http_status=422,
    )


def upstream_transport_error(*, uncertain: bool = False) -> ToolError:
    return ToolError(
        "UPSTREAM_ERROR",
        TRANSPORT_UNCERTAIN_MESSAGE if uncertain else TRANSPORT_MESSAGE,
        request_id="unavailable",
    )


def upstream_timeout(*, uncertain: bool = False) -> ToolError:
    return ToolError(
        "UPSTREAM_ERROR",
        TIMEOUT_UNCERTAIN_MESSAGE if uncertain else TIMEOUT_MESSAGE,
        request_id="unavailable",
    )


def internal_error() -> ToolError:
    return ToolError("INTERNAL", INTERNAL_MESSAGE, request_id="unavailable")


def unexpected_status(status: int) -> ToolError:
    """Map a 3xx or an unexpected success status to a sanitised error."""

    return ToolError(
        "UPSTREAM_ERROR",
        "The Creation API returned an unexpected response",
        request_id="unavailable",
        details={"status": status},
        http_status=status,
    )


def api_error(
    status: int,
    body: Any,
    request_id_header: str | None = None,
    retry_after_header: str | None = None,
) -> ToolError:
    """Convert an API error response to a :class:`ToolError`.

    A well-formed contract ``Error`` body is passed through unchanged.  A
    malformed or non-JSON body is replaced by the generic message for the
    status so that raw upstream text is never exposed.
    """

    retry_after = _retry_after(retry_after_header)
    if isinstance(body, Mapping):
        code = body.get("code")
        message = body.get("message")
        request_id = body.get("request_id")
        details = body.get("details")
        if (
            isinstance(code, str)
            and code in ERROR_CODES
            and isinstance(message, str)
            and isinstance(request_id, str)
            and (details is None or isinstance(details, Mapping))
        ):
            return ToolError(
                code,
                message,
                request_id=request_id,
                details=dict(details) if details else None,
                http_status=status,
                retry_after_seconds=retry_after,
            )

    code = STATUS_CODES.get(status, "INTERNAL" if status >= 500 else "INVALID_INPUT")
    message = GENERIC_MESSAGES.get(status, "The request failed")
    request_id = request_id_header if isinstance(request_id_header, str) and request_id_header else "unavailable"
    return ToolError(
        code,
        message,
        request_id=request_id,
        http_status=status,
        retry_after_seconds=retry_after,
    )


def _retry_after(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        seconds = int(raw)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


__all__ = [
    "ERROR_CODES",
    "ToolError",
    "api_error",
    "internal_error",
    "invalid_argument",
    "unexpected_status",
    "upstream_timeout",
    "upstream_transport_error",
]
