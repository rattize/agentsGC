"""Model and backend catalogue endpoints."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, Query

from studio.api import pagination
from studio.api.deps import AuthContext, get_container, require_scope
from studio.api.errors import ApiError
from studio.core.container import Container

router = APIRouter(prefix="/v1", tags=["catalog"])

MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
MODALITIES = {
    "audio",
    "image",
    "mesh",
    "voxel",
    "video",
    "motion",
    "voice",
    "conversion",
}


@router.get("/models")
def list_models(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    modality: str | None = Query(None),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    if modality is not None and modality not in MODALITIES:
        raise ApiError(422, "INVALID_INPUT", "modality is not recognised")
    page_size = pagination.limit(limit)
    scope = {"kind": "models", "modality": modality}
    payload = pagination.decode(container.cursor_secret, cursor, scope=scope)
    models = container.registry.list(modality)
    after: tuple[str, str] | None = None
    if payload and payload.get("after"):
        raw = payload["after"]
        if not isinstance(raw, list) or len(raw) != 2:
            raise ApiError(422, "INVALID_INPUT", "The cursor is not valid")
        after = (str(raw[0]), str(raw[1]))
    selected = [
        model for model in models if after is None or model.key > after
    ]
    page = selected[: page_size + 1]
    has_more = len(page) > page_size
    page = page[:page_size]
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret,
            kind="models",
            modality=modality,
            after=list(page[-1].key),
        )
    return {
        "items": [model.to_public() for model in page],
        "next_cursor": next_cursor,
    }


@router.get("/models/{model_id}/{version}")
def get_model(
    model_id: str,
    version: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not MODEL_ID.match(model_id) or not VERSION.match(version):
        raise ApiError(422, "INVALID_INPUT", "The model reference is not valid")
    model = container.registry.get(model_id, version)
    if model is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
    return model.to_public()


@router.get("/backends")
async def list_backends(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    page_size = pagination.limit(limit)
    scope = {"kind": "backends"}
    payload = pagination.decode(container.cursor_secret, cursor, scope=scope)
    after = str(payload.get("after", "")) if payload else ""
    # One health probe per backend, applied to the registry immediately so a
    # later /v1/models or submit sees the same availability and capability
    # schema.  Invalid ownership bindings are never contacted.
    await container.refresh_availability()
    items: list[dict[str, object]] = []
    for backend_id in sorted(container.adapters):
        if backend_id <= after:
            continue
        config = container.settings.backends.get(backend_id, {})
        items.append(
            {
                "id": backend_id,
                "type": str(config.get("type", "mock")),
                "health": container.backend_health.get(backend_id, "offline"),
                "enabled": bool(config.get("enabled", True)),
            }
        )
    page = items[: page_size + 1]
    has_more = len(page) > page_size
    page = page[:page_size]
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret, kind="backends", after=page[-1]["id"]
        )
    return {"items": page, "next_cursor": next_cursor}
