"""Browser session endpoints (``/v1/session``)."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from studio.api.bodies import read_json
from studio.api.deps import (
    AuthContext,
    authenticate,
    client_host,
    get_container,
    require_origin,
    require_scope,
)
from studio.api.errors import ApiError
from studio.core.config import Principal
from studio.core.container import Container
from studio.core.sessions import COOKIE_NAME

router = APIRouter(prefix="/v1", tags=["session"])


def session_document(principal: Principal) -> dict[str, object]:
    return {
        "principal_id": principal.id,
        "role": principal.role,
        "scopes": sorted(principal.scopes),
    }


@router.post("/session")
async def create_session(
    request: Request, container: Container = Depends(get_container)
) -> JSONResponse:
    settings = container.settings
    require_origin(request, settings)
    retry_after = container.limiter.check(
        "login", client_host(request), settings.auth.login_per_minute
    )
    if retry_after is not None:
        raise ApiError(
            429,
            "RATE_LIMITED",
            "Too many requests",
            headers={"Retry-After": str(math.ceil(retry_after))},
        )
    payload = await read_json(
        request, "SessionCreate", limit=settings.limits.json_body_bytes
    )
    principal = settings.auth.authenticate(str(payload["token"]))
    if (
        principal is None
        or principal.role != "operator"
        or "session" not in principal.scopes
    ):
        raise ApiError(401, "UNAUTHENTICATED", "Authentication required")
    token = container.sessions.create(principal)
    response = JSONResponse(session_document(principal))
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=settings.auth.session_ttl_seconds,
        httponly=True,
        samesite="strict",
        path="/v1",
        secure=settings.auth.cookie_secure,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/session")
async def get_session(
    auth: AuthContext = Depends(require_scope("session")),
) -> dict[str, object]:
    return session_document(auth.principal)


@router.delete("/session")
async def delete_session(
    auth: AuthContext = Depends(authenticate),
    container: Container = Depends(get_container),
) -> Response:
    if not auth.via_cookie or auth.session_token is None:
        raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
    container.sessions.revoke(auth.session_token)
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME, path="/v1", httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return response
