"""Asset endpoints (``/v1/assets``)."""

from __future__ import annotations

import asyncio
import errno
import os
import re
import uuid
from pathlib import Path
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


class _UploadIntake:
    """Own one upload temp; every disk operation runs in a StoreIO worker."""

    def __init__(self, objects: ObjectStore) -> None:
        self.objects = objects
        self.path: Path | None = None
        self.descriptor: int | None = None

    def open(self, declared_length: int | None) -> Path:
        path, descriptor = self.objects.new_upload_temp(declared_length)
        self.path = path
        self.descriptor = descriptor
        return path

    def write(self, chunk: bytes) -> None:
        if self.path is None or self.descriptor is None:
            raise OSError(errno.EIO, "The upload is not open")
        # Reserve before the bytes exist; the reservation covers this frame
        # until the ledger marks it visible after the write.
        self.objects.reserve_upload_bytes(self.path, len(chunk))
        view = memoryview(chunk)
        while view:
            written = os.write(self.descriptor, view)
            if written <= 0:
                raise OSError(errno.EIO, "The upload could not be written")
            view = view[written:]
        self.objects.commit_upload_bytes(self.path, len(chunk))

    def finish(self) -> None:
        if self.descriptor is None:
            raise OSError(errno.EIO, "The upload is not open")
        os.fsync(self.descriptor)
        descriptor = self.descriptor
        os.close(descriptor)
        self.descriptor = None

    def cleanup(self) -> None:
        descriptor = self.descriptor
        self.descriptor = None
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        path = self.path
        if path is not None:
            self.objects.discard_upload(path)
            self.path = None


def _upload_api_error(exc: BaseException) -> ApiError:
    if isinstance(exc, StorageError):
        if exc.code == "DISK_FULL":
            return ApiError(503, "DISK_FULL", "The configured storage is full")
        return ApiError(500, "INTERNAL", "The upload could not be stored")
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return ApiError(503, "DISK_FULL", "The configured storage is full")
        return ApiError(500, "INTERNAL", "The upload could not be stored")
    return ApiError(500, "INTERNAL", "The upload could not be stored")


async def _cleanup_upload(
    container: Container, operation: str, cleanup
) -> None:
    """Run cleanup off-loop now, or defer it while a worker still runs."""
    if container.store_io.has_inflight(operation):
        container.store_io.cleanup(operation, cleanup)
        return
    await container.store_io.cleanup_key(operation, cleanup)


async def _receive_upload(
    request: Request, container: Container, operation: str | None = None
):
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
    operation = operation or f"{IMPORT_IO}:{uuid.uuid4().hex}"
    intake = _UploadIntake(container.objects)
    received = 0
    try:
        # Every receive step is a tracked worker call: stream reads stay on
        # the event loop, while temp creation, writes, reservation updates and
        # fsync never block it.  A cancelled waiter leaves the worker tracked;
        # cleanup is deferred until the real write ends.
        await container.store_io.run(operation, intake.open, declared_length)
        async for chunk in read_chunks(request, limit):
            await container.store_io.run(operation, intake.write, chunk)
            received += len(chunk)
        await container.store_io.run(operation, intake.finish)
    except ApiError:
        await _cleanup_upload(container, operation, intake.cleanup)
        raise
    except (StorageError, OSError) as exc:
        error = _upload_api_error(exc)
        await _cleanup_upload(container, operation, intake.cleanup)
        raise error from None
    except BaseException:
        try:
            await _cleanup_upload(container, operation, intake.cleanup)
        except asyncio.CancelledError:
            pass
        raise
    if received <= 0:
        await _cleanup_upload(container, operation, intake.cleanup)
        raise ApiError(422, "INVALID_INPUT", "The uploaded file is empty")
    if declared_length is not None and received != declared_length:
        await _cleanup_upload(container, operation, intake.cleanup)
        raise ApiError(400, "INVALID_INPUT", "The request body length does not match")
    assert intake.path is not None
    return intake.path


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
    operation = f"{IMPORT_IO}:{uuid.uuid4().hex}"
    async with container.objects.upload_semaphore():
        path = await _receive_upload(request, container, operation)
        try:
            # The import copies the upload into the object store and commits its
            # row in a worker thread.  It is tracked by the composition root's
            # shared store-I/O tracker so a cancelled request (whose thread
            # cannot be cancelled) still finishes before the data root is handed
            # to the next owner.  The upload temp is only removed after that
            # thread really ended; an unlink failure stays tracked for a later
            # dispatcher tick instead of failing this committed response.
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
            await _cleanup_upload(
                container,
                operation,
                lambda: container.objects.discard_upload(path),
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
