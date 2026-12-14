"""Authentication and authorisation dependencies."""

from __future__ import annotations

import re
from dataclasses import dataclass

from fastapi import Depends, Request

from studio.api.errors import ApiError
from studio.core.config import Principal, Settings
from studio.core.container import Container
from studio.core.sessions import COOKIE_NAME

STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


def get_container(request: Request) -> Container:
    container = getattr(request.app.state, "container", None)
    if container is None:  # pragma: no cover - misconfiguration
        raise ApiError(500, "INTERNAL", "Server is not initialised")
    return container


def get_settings(container: Container = Depends(get_container)) -> Settings:
    return container.settings


@dataclass(frozen=True)
class AuthContext:
    principal: Principal
    via_cookie: bool
    session_token: str | None


def require_origin(request: Request, settings: Settings) -> None:
    """Enforce an exact Origin match for browser flows when configured.

    When ``auth.allowed_origins`` is empty (development profiles) the check is
    disabled; managed deployments must configure it.
    """
    if not settings.auth.allowed_origins:
        return
    origin = request.headers.get("origin")
    if origin is None or origin not in settings.auth.allowed_origins:
        raise ApiError(403, "FORBIDDEN", "The request origin is not allowed")


def authenticate(request: Request) -> AuthContext:
    container: Container = get_container(request)
    settings = container.settings
    header = request.headers.get("authorization")
    if header is not None:
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise ApiError(401, "UNAUTHENTICATED", "Authentication required")
        principal = settings.auth.authenticate(token.strip())
        if principal is None:
            raise ApiError(401, "UNAUTHENTICATED", "Authentication required")
        return AuthContext(principal=principal, via_cookie=False, session_token=None)

    cookie = request.cookies.get(COOKIE_NAME)
    if cookie:
        principal = container.sessions.resolve(cookie)
        if principal is not None:
            if request.method in STATE_CHANGING:
                require_origin(request, settings)
            return AuthContext(principal=principal, via_cookie=True, session_token=cookie)
    raise ApiError(401, "UNAUTHENTICATED", "Authentication required")


def require_scope(scope: str):
    def dependency(auth: AuthContext = Depends(authenticate)) -> AuthContext:
        if scope not in auth.principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
        return auth

    return dependency


def ensure_project(settings: Settings, principal: Principal, project_id: str) -> None:
    """Projects outside the principal's membership are indistinguishable from 404."""
    if project_id not in principal.projects:
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
    if settings.project(project_id) is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")


def project_filter(
    project_id: str | None,
    principal: Principal,
    settings: Settings,
    *,
    required: bool,
) -> str | None:
    if project_id is None:
        if required:
            raise ApiError(422, "INVALID_INPUT", "project_id is required")
        return None
    ensure_project(settings, principal, project_id)
    return project_id


def client_host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


UUID_V4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def validate_uuid(value: str, what: str = "id") -> str:
    if not UUID_V4.match(value):
        raise ApiError(422, "INVALID_INPUT", f"{what} is not valid")
    return value
