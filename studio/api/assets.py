"""Asset endpoints (``/v1/assets``)."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from studio.api.bodies import read_json
from studio.api.deps import (
    AuthContext,
    ensure_project,
    get_container,
    require_scope,
    validate_uuid,
)
from studio.api.errors import ApiError
from studio.core.container import Container
from studio.storage.objects import ObjectStore, StorageError

router = APIRouter(prefix="/v1", tags=["assets"])

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MODALITIES = frozenset(
    {"audio", "image", "mesh", "voxel", "video", "motion", "voice", "conversion"}
)
CHUNK = 64 * 1024


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if key is None or not IDEMPOTENCY_KEY.match(key):
        raise ApiError(422, "INVALID_INPUT", "Idempotency-Key is required")
    return key


def _require_octet_stream(request: Request) -> None:
    content_type = request.headers.get("content-type")
    if content_type is None:
        return
    if not content_type.lower().startswith("application/octet-stream"):
        raise ApiError(415, "UNSUPPORTED_MEDIA", "Expected an application/octet-stream body")


def _iter_file(path, start: int, end: int):
    remaining = end - start + 1
    with open(path, "rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


@router.get("/assets")
def list_assets(
    project_id: str = Query(...),
    modality: str | None = Query(None),
    tag: str | None = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    ensure_project(container.settings, auth.principal, project_id)
    if modality is not None and modality not in MODALITIES:
        raise ApiError(422, "INVALID_INPUT", "modality is not recognised")
    if tag is not None and not TAG.match(tag):
        raise ApiError(422, "INVALID_INPUT", "tag is not valid")
    return container.assets.list(auth.principal, project_id, modality, tag, limit, cursor)


@router.post("/assets")
async def import_asset(
    request: Request,
    project_id: str = Query(...),
    filename: str = Query(..., min_length=1, max_length=120),
    auth: AuthContext = Depends(require_scope("asset:write")),
    container: Container = Depends(get_container),
) -> JSONResponse:
    key = _idempotency_key(request)
    ensure_project(container.settings, auth.principal, project_id)
    _require_octet_stream(request)
    data = await request.body()
    asset = container.assets.import_asset(auth.principal, project_id, filename, data, key)
    return JSONResponse(
        asset, status_code=201, headers={"Location": f"/v1/assets/{asset['id']}"}
    )


@router.get("/assets/{asset_id}")
def get_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(asset_id, "asset_id")
    return container.assets.get(auth.principal, asset_id)


@router.patch("/assets/{asset_id}")
async def update_asset(
    asset_id: str,
    request: Request,
    auth: AuthContext = Depends(require_scope("asset:write")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(asset_id, "asset_id")
    payload = await read_json(
        request, "AssetPatch", limit=container.settings.limits.json_body_bytes
    )
    return container.assets.patch_tags(auth.principal, asset_id, payload["tags"])


@router.delete("/assets/{asset_id}")
def delete_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("asset:delete")),
    container: Container = Depends(get_container),
) -> Response:
    validate_uuid(asset_id, "asset_id")
    container.assets.delete(auth.principal, asset_id)
    return Response(status_code=204)


@router.get("/assets/{asset_id}/content")
def export_asset(
    asset_id: str,
    request: Request,
    download: bool = Query(False),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> Response:
    validate_uuid(asset_id, "asset_id")
    info = container.assets.content(auth.principal, asset_id)
    try:
        resolved = ObjectStore.read_range(info.path, request.headers.get("range"))
    except StorageError:
        raise ApiError(500, "INTERNAL", "The asset content is unavailable") from None
    disposition = "attachment" if download else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'{disposition}; filename="{info.filename}"',
        "Cache-Control": "private, max-age=0, no-store",
    }
    if resolved.status == 416:
        raise ApiError(
            416,
            "UNSATISFIABLE_RANGE",
            "The requested range cannot be satisfied",
            headers={**headers, "Content-Range": f"bytes */{resolved.total}"},
        )
    headers["Content-Length"] = str(resolved.length)
    if resolved.status == 206:
        headers["Content-Range"] = (
            f"bytes {resolved.start}-{resolved.end}/{resolved.total}"
        )
    return StreamingResponse(
        _iter_file(info.path, resolved.start, resolved.end),
        status_code=resolved.status,
        media_type=info.media_type,
        headers=headers,
    )


@router.get("/assets/{asset_id}/inspection")
def inspect_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(asset_id, "asset_id")
    return container.assets.inspection(auth.principal, asset_id)
