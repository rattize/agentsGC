"""API error envelope, middleware and exception handlers.

Every failure leaves the service as a single ``Error`` object with a public
``code``, a generalised ``message`` and a ``request_id``.  Upstream and
filesystem details never reach clients or logs.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("studio.api")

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
    503: "MODEL_UNAVAILABLE",
}

GENERIC_MESSAGES: Mapping[int, str] = {
    400: "The request could not be processed",
    401: "Authentication required",
    403: "The requested operation is not permitted",
    404: "The requested resource was not found",
    409: "The request conflicts with the current state",
    413: "The request body is too large",
    415: "The request media type is not supported",
    416: "The requested range cannot be satisfied",
    422: "The request is not valid",
    429: "Too many requests",
    500: "Internal server error",
    503: "The requested model is unavailable",
}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status = status
        self.code = code or STATUS_CODES.get(status, "INTERNAL")
        self.message = message or GENERIC_MESSAGES.get(status, "Request failed")
        self.details = dict(details) if details else None
        self.headers = dict(headers or {})
        super().__init__(self.message)


def error_payload(
    request_id: str,
    code: str,
    message: str,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": code, "message": message, "request_id": request_id}
    if details:
        payload["details"] = dict(details)
    return payload


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", str(uuid.uuid4()))


def _public_headers(status: int, headers: Mapping[str, str] | None) -> dict[str, str]:
    """Add headers the public contract requires for a status code."""
    resolved = dict(headers or {})
    if status == 401:
        resolved.setdefault("WWW-Authenticate", "Bearer")
    if status == 503:
        # OpenAPI ``Unavailable`` requires Retry-After (seconds).
        resolved.setdefault("Retry-After", "5")
    return resolved


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=error_payload(_request_id(request), exc.code, exc.message, exc.details),
            headers=_public_headers(exc.status, exc.headers),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = {
            "errors": [
                {
                    "path": "/".join(str(part) for part in error.get("loc", ())),
                    "reason": error.get("msg", "invalid"),
                }
                for error in exc.errors()[:8]
            ]
        }
        return JSONResponse(
            status_code=422,
            content=error_payload(
                _request_id(request), "INVALID_INPUT", GENERIC_MESSAGES[422], details
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        status = exc.status_code if exc.status_code in STATUS_CODES else 500
        return JSONResponse(
            status_code=status,
            content=error_payload(
                _request_id(request), STATUS_CODES[status], GENERIC_MESSAGES[status]
            ),
            headers=_public_headers(status, getattr(exc, "headers", None)),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        request_id = _request_id(request)
        logger.error(
            "unhandled error request_id=%s type=%s", request_id, type(exc).__name__
        )
        return JSONResponse(
            status_code=500,
            content=error_payload(request_id, "INTERNAL", GENERIC_MESSAGES[500]),
        )


Scope = dict[str, Any]
ASGIApp = Callable[[Scope, Callable[[], Awaitable[Scope]], Callable[[Scope], Awaitable[None]]], Awaitable[None]]


class RequestContextMiddleware:
    """Assign a request id, enforce Host allowlist and cap the body size."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        json_limit: int,
        upload_limit: int,
        upload_paths: tuple[str, ...] = ("/v1/assets",),
        allowed_hosts: tuple[str, ...] = (),
    ) -> None:
        self.app = app
        self.json_limit = json_limit
        self.upload_limit = upload_limit
        self.upload_paths = upload_paths
        self.allowed_hosts = allowed_hosts

    def _limit_for(self, path: str) -> int:
        if path in self.upload_paths:
            return self.upload_limit
        return self.json_limit

    async def __call__(self, scope: Scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        request_id = str(uuid.uuid4())
        state["request_id"] = request_id

        if self.allowed_hosts:
            host = ""
            for name, value in scope.get("headers", ()):
                if name == b"host":
                    host = value.decode("latin-1")
                    break
            hostname = host.rsplit(":", 1)[0] if host and not host.startswith("[") else host
            if hostname not in self.allowed_hosts:
                await self._reject(send, request_id, 400, "INVALID_INPUT", "Unrecognised Host")
                return

        limit = self._limit_for(scope.get("path", ""))
        declared = None
        for name, value in scope.get("headers", ()):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared > limit:
            await self._reject(send, request_id, 413, "TOO_LARGE", "The request body is too large")
            return

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # Stop the application before it buffers another frame.
                    raise ApiError(413, "TOO_LARGE", "The request body is too large")
            return message

        await self.app(scope, limited_receive, send)

    async def _reject(self, send, request_id: str, status: int, code: str, message: str) -> None:
        body = json.dumps(error_payload(request_id, code, message)).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def install_middleware(app: FastAPI, *, json_limit: int, upload_limit: int, allowed_hosts: tuple[str, ...] = ()) -> None:
    app.add_middleware(
        RequestContextMiddleware,
        json_limit=json_limit,
        upload_limit=upload_limit,
        allowed_hosts=allowed_hosts,
    )
