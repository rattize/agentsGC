"""Asset endpoints (``/v1/assets``)."""

from __future__ import annotations

import asyncio
import errno
import os
import re
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from studio.api.bodies import read_chunks, read_json
from studio.api.deps import (
    AuthContext,
    ensure_project,
    get_container,
    require_scope,
    validate_uuid,
)
from studio.api.errors import ApiError
from studio.core.container import Container
from studio.core.storeio import IMPORT_IO
from studio.storage.objects import ObjectStore, RangeResult, StorageError

if TYPE_CHECKING:
    from studio.core.assets import ContentInfo

router = APIRouter(prefix="/v1", tags=["assets"])

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MODALITIES = frozenset(
    {"audio", "image", "mesh", "voxel", "video", "motion", "voice", "conversion"}
)
CHUNK = 64 * 1024
CONTENT_IO = "assets:content"
DELETE_IO = "assets:delete"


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


class _AssetStream(StreamingResponse):
    def __init__(
        self, container: Container, info: ContentInfo, resolved: RangeResult,
        headers: dict[str, str],
    ) -> None:
        self._io = container.store_io
        self._release = container.assets.release_content
        self._info = info
        self._read: asyncio.Future[bytes] | None = None
        super().__init__(
            self._chunks(resolved.start, resolved.length), status_code=resolved.status,
            media_type=info.media_type, headers=headers,
        )

    async def _chunks(self, offset: int, remaining: int):
        while remaining:
            self._read = self._io.start(
                CONTENT_IO, os.pread, self._info.fd, min(CHUNK, remaining), offset
            )
            chunk = await asyncio.shield(self._read)
            if not chunk:
                break
            offset += len(chunk)
            remaining -= len(chunk)
            yield chunk

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except BaseException:
            self._start_release()
            raise
        else:
            if (release := self._start_release()) is not None:
                await asyncio.shield(release)

    def _start_release(self) -> asyncio.Future[None] | None:
        if self._read is not None and not self._read.done():
            # The read thread can outlive a disconnect. Register release
            # as soon as it ends, before the StoreIO waiter can resume.
            self._read.add_done_callback(
                lambda _: self._io.start(CONTENT_IO, self._release, self._info)
            )
            return None
        return self._io.start(CONTENT_IO, self._release, self._info)


async def _open_content(container: Container, auth: AuthContext, asset_id: str) -> ContentInfo:
    opening = container.store_io.start(
        CONTENT_IO, container.assets.open_content, auth.principal, asset_id
    )
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        def release_abandoned(future: asyncio.Future[ContentInfo]) -> None:
            if not future.cancelled() and future.exception() is None:
                container.store_io.start(CONTENT_IO, container.assets.release_content, future.result())

        if opening.done():
            release_abandoned(opening)
        else:
            opening.add_done_callback(release_abandoned)
        raise


async def _receive_upload(request: Request, container: Container):
    limit = container.settings.limits.upload_bytes
    declared = request.headers.get("content-length")
    declared_length: int | None = None
    if declared is not None:
        try:
            declared_length = int(declared)
        except ValueError:
            raise ApiError(400, "INVALID_INPUT", "The request body length is not valid") from None
        if declared_length > limit:
            raise ApiError(413, "TOO_LARGE", "The request body is too large")
    try:
        # A declared length is reserved before a single byte is read; a chunked
        # body grows the same reservation frame by frame.
        path, descriptor = container.objects.new_upload_temp(declared_length)
    except StorageError as exc:
        if exc.code == "DISK_FULL":
            raise ApiError(503, "DISK_FULL", "The configured storage is full") from None
        raise ApiError(500, "INTERNAL", "The upload could not be stored") from None
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise ApiError(503, "DISK_FULL", "The configured storage is full") from None
        raise ApiError(500, "INTERNAL", "The upload could not be stored") from None
    received = 0
    try:
        with os.fdopen(descriptor, "wb") as writer:
            async for chunk in read_chunks(request, limit):
                container.objects.reserve_upload_bytes(path, len(chunk))
                received += len(chunk)
                writer.write(chunk)
                writer.flush()
                container.objects.commit_upload_bytes(path, len(chunk))
            writer.flush()
            os.fsync(writer.fileno())
    except ApiError:
        container.objects.discard_upload(path)
        raise
    except StorageError as exc:
        container.objects.discard_upload(path)
        if exc.code == "DISK_FULL":
            raise ApiError(503, "DISK_FULL", "The configured storage is full") from None
        raise ApiError(500, "INTERNAL", "The upload could not be stored") from None
    except OSError as exc:
        container.objects.discard_upload(path)
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise ApiError(503, "DISK_FULL", "The configured storage is full") from None
        raise ApiError(500, "INTERNAL", "The upload could not be stored") from None
    except BaseException:
        container.objects.discard_upload(path)
        raise
    if received <= 0:
        container.objects.discard_upload(path)
        raise ApiError(422, "INVALID_INPUT", "The uploaded file is empty")
    if declared_length is not None and received != declared_length:
        container.objects.discard_upload(path)
        raise ApiError(400, "INVALID_INPUT", "The request body length does not match")
    return path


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
    async with container.objects.upload_semaphore():
        path = await _receive_upload(request, container)
        operation = f"{IMPORT_IO}:{path.name}"
        try:
            # The import copies the upload into the object store and commits its
            # row in a worker thread.  It is tracked by the composition root's
            # shared store-I/O tracker so a cancelled request (whose thread
            # cannot be cancelled) still finishes before the data root is handed
            # to the next owner.  The upload temp is only removed after that
            # thread really ended.
            asset = await container.store_io.run(
                operation,
                container.assets.import_asset_file,
                auth.principal,
                project_id,
                filename,
                path,
                key,
            )
        finally:
            container.store_io.cleanup(
                operation, lambda: container.objects.discard_upload(path)
            )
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
async def delete_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("asset:delete")),
    container: Container = Depends(get_container),
) -> Response:
    validate_uuid(asset_id, "asset_id")
    await container.store_io.run(DELETE_IO, container.assets.delete, auth.principal, asset_id)
    return Response(status_code=204)


@router.get("/assets/{asset_id}/content")
async def export_asset(
    asset_id: str,
    request: Request,
    download: bool = Query(False),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> Response:
    validate_uuid(asset_id, "asset_id")
    info = await _open_content(container, auth, asset_id)
    try:
        resolved = ObjectStore.read_range_fd(info.fd, request.headers.get("range"))
    except StorageError:
        await container.store_io.run(CONTENT_IO, container.assets.release_content, info)
        raise ApiError(500, "INTERNAL", "The asset content is unavailable") from None
    disposition = "attachment" if download else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'{disposition}; filename="{info.filename}"',
        "Cache-Control": "private, max-age=0, no-store",
    }
    if resolved.status == 416:
        await container.store_io.run(CONTENT_IO, container.assets.release_content, info)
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
    try:
        return _AssetStream(container, info, resolved, headers)
    except BaseException:
        await container.store_io.run(CONTENT_IO, container.assets.release_content, info)
        raise


@router.get("/assets/{asset_id}/inspection")
def inspect_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(asset_id, "asset_id")
    return container.assets.inspection(auth.principal, asset_id)
