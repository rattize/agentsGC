"""Test-only contract-shaped API (``CREATION_PROFILE=fake-api``).

The fake API serves deterministic fixtures that satisfy
``contracts/schemas/types.json`` so GUI and MCP clients can be developed and
tested without a database, adapters or GPU.  It enforces the real bearer auth
and scope rules from configuration.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from studio.api import fixtures, pagination
from studio.api.bodies import read_json
from studio.api.deps import (
    AuthContext,
    ensure_project,
    get_container,
    require_scope,
)
from studio.api.errors import ApiError
from studio.api.session import router as session_router
from studio.core import schema
from studio.core.clock import format_timestamp
from studio.core.config import Settings
from studio.core.container import Container

router = APIRouter(prefix="/v1", tags=["fake"])

FILENAME = re.compile(r"^[^/\\\x00-\x1f\x7f]{1,120}$")
TAG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
UUID_V4 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}


def deterministic_uuid(seed: str) -> str:
    raw = bytearray(hashlib.sha256(seed.encode("utf-8")).digest()[:16])
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_sha256(value: object) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return _sha256(canonical.encode("utf-8"))


class FakeState:
    def __init__(self, container: Container) -> None:
        self.container = container
        self.jobs: dict[str, dict[str, Any]] = {}
        self.assets: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        self.idempotency: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.polls: dict[str, int] = {}
        self.tombstones: set[str] = set()
        self.seeded = False

    # -- fixtures -------------------------------------------------------
    def seed(self) -> None:
        if self.seeded:
            return
        self.seeded = True
        settings = self.container.settings
        now = format_timestamp(self.container.clock.now())
        image_bytes = fixtures.png_checkerboard()
        wav_bytes = fixtures.wav_tone()
        glb_bytes = fixtures.glb_triangle()
        voxel_bytes = fixtures.voxel_json()
        preview_bytes = fixtures.png_checkerboard(width=16, height=4, cell=1)

        def add(
            asset_id: str,
            project_id: str,
            job_id: str | None,
            ordinal: int | None,
            model: tuple[str, str] | None,
            modality: str,
            format_name: str,
            data: bytes,
            role: str = "source",
            origin: str = "mock",
            parents: tuple[str, ...] = (),
            prompt: str | None = None,
            seed: int | None = None,
        ) -> None:
            media_type = fixtures.media_type_for_format(format_name)
            self.assets[asset_id] = {
                "id": asset_id,
                "project_id": project_id,
                "job_id": job_id,
                "created_at": now,
                "model": {"id": model[0], "version": model[1]} if model else None,
                "model_revision": "fixture-1" if model else None,
                "origin": origin,
                "mock": True,
                "role": role,
                "modality": modality,
                "prompt": prompt,
                "seed": seed,
                "parameters": {"prompt": prompt, "seed": seed} if prompt else {},
                "format": format_name,
                "media_type": media_type,
                "bytes": len(data),
                "sha256": _sha256(data),
                "parent_asset_ids": list(parents),
                "tags": [],
                "filename": f"fixture.{format_name}",
            }
            self.blobs[asset_id] = data

        add(
            "44444444-4444-4444-8444-444444444444",
            "demo",
            None,
            None,
            ("mock-image", "1"),
            "image",
            "png",
            image_bytes,
            prompt="checkerboard",
            seed=12,
        )
        add(
            "33333333-3333-4333-8333-333333333333",
            "demo",
            "22222222-2222-4222-8222-222222222222",
            0,
            ("mock-audio", "1"),
            "audio",
            "wav",
            wav_bytes,
            prompt="chime",
            seed=7,
        )
        add(
            "55555555-5555-4555-8555-555555555555",
            "demo",
            None,
            None,
            ("mock-mesh", "1"),
            "mesh",
            "glb",
            glb_bytes,
            prompt="triangle",
            seed=3,
        )
        add(
            "66666666-6666-4666-8666-666666666666",
            "demo",
            None,
            None,
            ("mock-voxel", "1"),
            "voxel",
            "voxel-json",
            voxel_bytes,
            prompt="cube",
            seed=1,
        )
        add(
            "77777777-7777-4777-8777-777777777777",
            "demo",
            "22222222-2222-4222-8222-222222222222",
            1,
            ("mock-audio", "1"),
            "image",
            "png",
            preview_bytes,
            role="preview",
            origin="derived",
            parents=("33333333-3333-4333-8333-333333333333",),
        )

        self.jobs["11111111-1111-4111-8111-111111111111"] = self._job_document(
            job_id="11111111-1111-4111-8111-111111111111",
            project_id="demo",
            principal_id="bot",
            model_id="mock-image",
            model_version="1",
            modality="image",
            parameters={"prompt": "sunrise", "seed": 12},
            state="QUEUED",
            priority="normal",
            created_at=now,
        )
        succeeded = self._job_document(
            job_id="22222222-2222-4222-8222-222222222222",
            project_id="demo",
            principal_id="bot",
            model_id="mock-audio",
            model_version="1",
            modality="audio",
            parameters={"prompt": "chime", "seed": 7},
            state="SUCCEEDED",
            priority="normal",
            created_at=now,
        )
        succeeded["artifact_ids"] = ["33333333-3333-4333-8333-333333333333"]
        succeeded["progress"] = {"stage": "completed", "percent": 100.0}
        self.jobs[succeeded["id"]] = succeeded

    def _job_document(
        self,
        *,
        job_id: str,
        project_id: str,
        principal_id: str,
        model_id: str,
        model_version: str,
        modality: str,
        parameters: dict[str, Any],
        state: str,
        priority: str,
        created_at: str,
    ) -> dict[str, Any]:
        return {
            "id": job_id,
            "project_id": project_id,
            "principal_id": principal_id,
            "model": {"id": model_id, "version": model_version},
            "modality": modality,
            "revision": 0,
            "state": state,
            "mock": True,
            "priority": priority,
            "created_at": created_at,
            "updated_at": created_at,
            "parameters": parameters,
            "input_asset_ids": [],
            "artifact_ids": [],
            "wait_reason": None,
            "progress": {"stage": "queued", "percent": None},
            "error": None,
        }

    def advance(self, job: dict[str, Any]) -> None:
        """Deterministically move a fake job towards success on each poll."""
        if job["state"] in TERMINAL:
            return
        job_id = job["id"]
        count = self.polls.get(job_id, 0) + 1
        self.polls[job_id] = count
        now = format_timestamp(self.container.clock.now())
        if count == 1:
            job["state"] = "RUNNING"
            job["progress"] = {"stage": "running", "percent": 45.0}
            job["revision"] += 1
            job["updated_at"] = now
            return
        if count < 3:
            job["progress"] = {"stage": "running", "percent": 80.0}
            job["updated_at"] = now
            return
        asset_id = deterministic_uuid(f"{job_id}#0")
        if asset_id not in self.assets:
            modality = job["modality"]
            if modality == "audio":
                data, format_name = fixtures.wav_tone(), "wav"
            elif modality == "mesh":
                data, format_name = fixtures.glb_triangle(), "glb"
            elif modality == "voxel":
                data, format_name = fixtures.voxel_json(), "voxel-json"
            else:
                data, format_name = fixtures.png_checkerboard(), "png"
            self.assets[asset_id] = {
                "id": asset_id,
                "project_id": job["project_id"],
                "job_id": job_id,
                "created_at": now,
                "model": dict(job["model"]),
                "model_revision": "fixture-1",
                "origin": "mock",
                "mock": True,
                "role": "source",
                "modality": modality,
                "prompt": job["parameters"].get("prompt"),
                "seed": job["parameters"].get("seed"),
                "parameters": dict(job["parameters"]),
                "format": format_name,
                "media_type": fixtures.media_type_for_format(format_name),
                "bytes": len(data),
                "sha256": _sha256(data),
                "parent_asset_ids": [],
                "tags": [],
                "filename": f"{job['model']['id']}.{format_name}",
            }
            self.blobs[asset_id] = data
        job["state"] = "SUCCEEDED"
        job["artifact_ids"] = [asset_id]
        job["progress"] = {"stage": "completed", "percent": 100.0}
        job["revision"] += 1
        job["updated_at"] = now

    # -- lookups --------------------------------------------------------
    def visible_job(self, settings: Settings, principal, job_id: str) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None or not settings.may_read(principal, job["project_id"]):
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        self.advance(job)
        return job

    def visible_asset(self, settings: Settings, principal, asset_id: str) -> dict[str, Any]:
        asset = self.assets.get(asset_id)
        if (
            asset is None
            or asset_id in self.tombstones
            or not settings.may_read(principal, asset["project_id"])
        ):
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        return asset


_STATE: FakeState | None = None


def _state(container: Container) -> FakeState:
    global _STATE
    if _STATE is None or _STATE.container is not container:
        _STATE = FakeState(container)
        _STATE.seed()
    return _STATE


def _models(container: Container) -> dict[tuple[str, str], dict[str, Any]]:
    schema_defs = schema.types_schema()["$defs"]
    mock_schema = schema_defs["MockParameters"]
    audio_schema = schema_defs["StableAudioParameters"]

    def model(
        model_id: str,
        name: str,
        modality: str,
        backend_id: str,
        input_schema: dict[str, Any],
        output_formats: list[str],
        *,
        mock: bool = True,
        availability: str = "ready",
        installation: str = "installed",
        lane: str = "cpu",
        peak_vram_mib: int | None = None,
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        return {
            "id": model_id,
            "version": "1",
            "name": name,
            "backend_id": backend_id,
            "modality": modality,
            "installation": installation,
            "availability": availability,
            "mock": mock,
            "input_schema": input_schema,
            "resources": {
                "lane": lane,
                "peak_vram_mib": peak_vram_mib,
                "timeout_seconds": timeout_seconds,
            },
            "output_formats": output_formats,
            "license_url": None,
        }

    models = [
        model("mock-image", "Mock Image", "image", "mock", mock_schema, ["png"]),
        model("mock-audio", "Mock Audio", "audio", "mock", mock_schema, ["wav"]),
        model("mock-mesh", "Mock Mesh", "mesh", "mock", mock_schema, ["glb"]),
        model("mock-voxel", "Mock Voxel", "voxel", "mock", mock_schema, ["voxel-json"]),
        model(
            "stable-audio",
            "Stable Audio 3 (managed)",
            "audio",
            "stable-audio",
            audio_schema,
            ["wav", "ogg"],
            mock=False,
            availability="unqualified",
            installation="missing",
            lane="gpu",
            peak_vram_mib=5120,
            timeout_seconds=600,
        ),
    ]
    return {(item["id"], item["version"]): item for item in models}


def _session_scope(auth: AuthContext) -> str:
    return auth.principal.id


@router.get("/projects")
def fake_projects(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    project_ids = sorted(auth.principal.projects)
    payload = pagination.decode(
        container.cursor_secret, cursor, scope={"kind": "projects", "principal": auth.principal.id}
    )
    after = str(payload.get("after", "")) if payload else ""
    remaining = [pid for pid in project_ids if pid > after]
    page = remaining[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    items = []
    for project_id in page:
        project = container.settings.project(project_id)
        if project:
            items.append({"id": project.id, "name": project.name})
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret,
            kind="projects",
            principal=auth.principal.id,
            after=page[-1],
        )
    return {"items": items, "next_cursor": next_cursor}


@router.get("/models")
def fake_models(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    modality: str | None = Query(None),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    catalogue = _models(container)
    items = [
        document
        for key, document in sorted(catalogue.items())
        if modality is None or document["modality"] == modality
    ]
    payload = pagination.decode(
        container.cursor_secret, cursor, scope={"kind": "models", "modality": modality}
    )
    after = str(payload.get("after", "")) if payload else ""
    items = [item for item in items if f"{item['id']}@{item['version']}" > after]
    page = items[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret,
            kind="models",
            modality=modality,
            after=f"{page[-1]['id']}@{page[-1]['version']}",
        )
    return {"items": page, "next_cursor": next_cursor}


@router.get("/models/{model_id}/{version}")
def fake_model(
    model_id: str,
    version: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not SLUG.match(model_id) or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", version):
        raise ApiError(422, "INVALID_INPUT", "The model reference is not valid")
    document = _models(container).get((model_id, version))
    if document is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
    return document


@router.get("/backends")
def fake_backends(
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
) -> dict[str, Any]:
    items = [
        {"id": "mock", "type": "mock", "health": "ok", "enabled": True},
        {"id": "stable-audio", "type": "http", "health": "offline", "enabled": False},
    ]
    page = items[:limit]
    return {"items": page, "next_cursor": None}


@router.get("/gpu")
def fake_gpu(
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    state = _state(container)
    active = next(
        (job["id"] for job in state.jobs.values() if job["state"] in {"PREPARING", "LOADING", "RUNNING"}),
        None,
    )
    return {
        "state": "RESERVED" if active else "IDLE",
        "simulated": True,
        "device_uuid": "fake-gpu-0000",
        "total_mib": 24576,
        "free_mib": 23900 if active else 24000,
        "temperature_c": 52,
        "external_compute_count": 0,
        "observed_at": format_timestamp(container.clock.now()),
        "active_job_id": active,
        "reason": None,
    }


@router.post("/jobs")
async def fake_submit_job(
    request: Request,
    auth: AuthContext = Depends(require_scope("generate")),
    container: Container = Depends(get_container),
) -> JSONResponse:
    settings = container.settings
    key = request.headers.get("idempotency-key")
    if key is None or not re.match(r"^[A-Za-z0-9._-]{8,128}$", key):
        raise ApiError(422, "INVALID_INPUT", "Idempotency-Key is required")
    retry_after = container.limiter.check(
        "generate", auth.principal.id, settings.limits.generate_per_minute
    )
    if retry_after is not None:
        raise ApiError(
            429, "RATE_LIMITED", "Too many requests",
            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
        )
    payload = await read_json(request, "JobSubmit", limit=settings.limits.json_body_bytes)
    project_id = str(payload["project_id"])
    ensure_project(settings, auth.principal, project_id)
    if not settings.may_generate(auth.principal, project_id):
        raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
    model_ref = payload["model"]
    catalogue = _models(container)
    document = catalogue.get((str(model_ref["id"]), str(model_ref["version"])))
    if document is None:
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
    if document["availability"] != "ready":
        raise ApiError(503, "MODEL_UNAVAILABLE", "The requested model is unavailable")
    parameter_schema = (
        "StableAudioParameters" if document["id"] == "stable-audio" else "MockParameters"
    )
    try:
        schema.validate(parameter_schema, payload["parameters"])
    except Exception as exc:
        raise ApiError(
            422,
            "INVALID_INPUT",
            "The request is not valid",
            details={"errors": [schema.summarise(exc)]},
        ) from None

    request_sha = _json_sha256(payload)
    state = _state(container)
    idem_key = (auth.principal.id, key)
    existing = state.idempotency.get(idem_key)
    if existing is not None:
        existing_sha, existing_id, kind = existing
        if existing_sha != request_sha or kind != "job":
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was reused")
        job = state.visible_job(settings, auth.principal, existing_id)
        return JSONResponse(job, status_code=202, headers={"Location": f"/v1/jobs/{job['id']}"})

    job_id = deterministic_uuid(f"{auth.principal.id}:{key}")
    now = format_timestamp(container.clock.now())
    job = state._job_document(
        job_id=job_id,
        project_id=project_id,
        principal_id=auth.principal.id,
        model_id=str(model_ref["id"]),
        model_version=str(model_ref["version"]),
        modality=str(document["modality"]),
        parameters=dict(payload["parameters"]),
        state="QUEUED",
        priority=str(payload.get("priority", "normal")),
        created_at=now,
    )
    job["input_asset_ids"] = list(payload.get("input_asset_ids", []))
    state.jobs[job_id] = job
    state.idempotency[idem_key] = (request_sha, job_id, "job")
    return JSONResponse(job, status_code=202, headers={"Location": f"/v1/jobs/{job_id}"})


@router.get("/jobs")
def fake_list_jobs(
    project_id: str = Query(...),
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    state: str | None = Query(None),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    ensure_project(container.settings, auth.principal, project_id)
    store = _state(container)
    jobs = [
        job
        for job in store.jobs.values()
        if job["project_id"] == project_id and (state is None or job["state"] == state)
    ]
    for job in jobs:
        store.advance(job)
    jobs.sort(key=lambda job: job["id"], reverse=True)
    payload = pagination.decode(
        container.cursor_secret,
        cursor,
        scope={"kind": "jobs", "project": project_id, "state": state},
    )
    after = str(payload.get("after", "")) if payload else ""
    jobs = [job for job in jobs if job["id"] < after or after == ""]
    page = jobs[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret,
            kind="jobs",
            project=project_id,
            state=state,
            after=page[-1]["id"],
        )
    return {"items": page, "next_cursor": next_cursor}


@router.get("/jobs/{job_id}")
def fake_get_job(
    job_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not UUID_V4.match(job_id):
        raise ApiError(422, "INVALID_INPUT", "The job id is not valid")
    return _state(container).visible_job(container.settings, auth.principal, job_id)


@router.post("/jobs/{job_id}/cancel")
def fake_cancel_job(
    job_id: str,
    auth: AuthContext = Depends(require_scope("generate")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not UUID_V4.match(job_id):
        raise ApiError(422, "INVALID_INPUT", "The job id is not valid")
    store = _state(container)
    job = store.visible_job(container.settings, auth.principal, job_id)
    if auth.principal.role != "operator" and job["principal_id"] != auth.principal.id:
        raise ApiError(403, "FORBIDDEN", "The requested operation is not permitted")
    if job["state"] in TERMINAL:
        return job
    job["state"] = "CANCELLED"
    job["artifact_ids"] = []
    job["error"] = None
    job["progress"] = {"stage": "cancelled", "percent": None}
    job["revision"] += 1
    job["updated_at"] = format_timestamp(container.clock.now())
    return job


@router.get("/assets")
def fake_list_assets(
    project_id: str = Query(...),
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    modality: str | None = Query(None),
    tag: str | None = Query(None),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    ensure_project(container.settings, auth.principal, project_id)
    store = _state(container)
    assets = [
        asset
        for asset in store.assets.values()
        if asset["project_id"] == project_id
        and asset["id"] not in store.tombstones
        and (modality is None or asset["modality"] == modality)
        and (tag is None or tag in asset["tags"])
    ]
    assets.sort(key=lambda asset: (asset["created_at"], asset["id"]), reverse=True)
    payload = pagination.decode(
        container.cursor_secret,
        cursor,
        scope={"kind": "assets", "project": project_id, "modality": modality, "tag": tag},
    )
    after = payload.get("after") if payload else None
    if after:
        assets = [
            asset for asset in assets if [asset["created_at"], asset["id"]] < list(after)
        ]
    page = assets[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        next_cursor = pagination.encode(
            container.cursor_secret,
            kind="assets",
            project=project_id,
            modality=modality,
            tag=tag,
            after=[page[-1]["created_at"], page[-1]["id"]],
        )
    return {"items": page, "next_cursor": next_cursor}


@router.post("/assets")
async def fake_import_asset(
    request: Request,
    filename: str = Query(..., min_length=1, max_length=120),
    project_id: str = Query(...),
    auth: AuthContext = Depends(require_scope("asset:write")),
    container: Container = Depends(get_container),
) -> JSONResponse:
    settings = container.settings
    ensure_project(settings, auth.principal, project_id)
    if not FILENAME.match(filename):
        raise ApiError(422, "INVALID_INPUT", "filename is not valid")
    key = request.headers.get("idempotency-key")
    if key is None or not re.match(r"^[A-Za-z0-9._-]{8,128}$", key):
        raise ApiError(422, "INVALID_INPUT", "Idempotency-Key is required")
    retry_after = container.limiter.check(
        "import", auth.principal.id, settings.limits.import_per_minute
    )
    if retry_after is not None:
        raise ApiError(
            429, "RATE_LIMITED", "Too many requests",
            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
        )
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_bytes = int(declared)
        except ValueError:
            raise ApiError(400, "INVALID_INPUT", "Content-Length is not valid") from None
        if declared_bytes > settings.limits.upload_bytes:
            raise ApiError(413, "TOO_LARGE", "The request body is too large")
    data = await request.body()
    if len(data) > settings.limits.upload_bytes:
        raise ApiError(413, "TOO_LARGE", "The request body is too large")
    if not data:
        raise ApiError(422, "INVALID_INPUT", "The uploaded file is empty")
    format_name, media_type = fixtures.detect_media(data)
    if media_type == "application/octet-stream":
        raise ApiError(415, "UNSUPPORTED_MEDIA", "The uploaded format is not supported")

    request_sha = _sha256(f"{project_id}\x00{filename}\x00".encode() + data)
    state = _state(container)
    idem_key = (auth.principal.id, key)
    existing = state.idempotency.get(idem_key)
    if existing is not None:
        existing_sha, existing_id, kind = existing
        if existing_sha != request_sha or kind != "asset" or existing_id not in state.assets:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was reused")
        asset = state.assets[existing_id]
        return JSONResponse(
            asset, status_code=201, headers={"Location": f"/v1/assets/{asset['id']}"}
        )

    asset_id = deterministic_uuid(f"import:{auth.principal.id}:{key}")
    now = format_timestamp(container.clock.now())
    modality = {
        "png": "image",
        "wav": "audio",
        "ogg": "audio",
        "glb": "mesh",
        "voxel-json": "voxel",
        "mp4": "video",
        "webm": "video",
    }[format_name]
    asset = {
        "id": asset_id,
        "project_id": project_id,
        "job_id": None,
        "created_at": now,
        "model": None,
        "model_revision": None,
        "origin": "imported",
        "mock": False,
        "role": "source",
        "modality": modality,
        "prompt": None,
        "seed": None,
        "parameters": {},
        "format": format_name,
        "media_type": media_type,
        "bytes": len(data),
        "sha256": _sha256(data),
        "parent_asset_ids": [],
        "tags": [],
        "filename": filename,
    }
    state.assets[asset_id] = asset
    state.blobs[asset_id] = data
    state.idempotency[idem_key] = (request_sha, asset_id, "asset")
    return JSONResponse(asset, status_code=201, headers={"Location": f"/v1/assets/{asset_id}"})


@router.get("/assets/{asset_id}")
def fake_get_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not UUID_V4.match(asset_id):
        raise ApiError(422, "INVALID_INPUT", "The asset id is not valid")
    return _state(container).visible_asset(container.settings, auth.principal, asset_id)


@router.patch("/assets/{asset_id}")
async def fake_update_asset(
    asset_id: str,
    request: Request,
    auth: AuthContext = Depends(require_scope("asset:write")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not UUID_V4.match(asset_id):
        raise ApiError(422, "INVALID_INPUT", "The asset id is not valid")
    store = _state(container)
    asset = store.visible_asset(container.settings, auth.principal, asset_id)
    payload = await read_json(
        request, "AssetPatch", limit=container.settings.limits.json_body_bytes
    )
    tags = payload["tags"]
    for tag in tags:
        if not TAG.match(tag):
            raise ApiError(422, "INVALID_INPUT", "A tag is not valid")
    asset["tags"] = list(tags)
    return asset


@router.delete("/assets/{asset_id}")
def fake_delete_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("asset:delete")),
    container: Container = Depends(get_container),
) -> Response:
    if not UUID_V4.match(asset_id):
        raise ApiError(422, "INVALID_INPUT", "The asset id is not valid")
    store = _state(container)
    if asset_id in store.tombstones:
        return Response(status_code=204)
    asset = store.visible_asset(container.settings, auth.principal, asset_id)
    for job in store.jobs.values():
        if job["state"] in TERMINAL:
            continue
        if asset_id in job.get("input_asset_ids", []):
            raise ApiError(409, "CONFLICT", "The asset is in use by an active job")
    store.tombstones.add(asset_id)
    return Response(status_code=204)


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    if not header.startswith("bytes="):
        return None
    spec = header[len("bytes=") :].strip()
    if "," in spec:
        return None
    start_text, _, end_text = spec.partition("-")
    try:
        if start_text == "":
            suffix = int(end_text)
            if suffix <= 0:
                return None
            start = max(0, size - suffix)
            return start, size - 1
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


@router.get("/assets/{asset_id}/content")
def fake_export_asset(
    asset_id: str,
    request: Request,
    download: bool = Query(False),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> Response:
    if not UUID_V4.match(asset_id):
        raise ApiError(422, "INVALID_INPUT", "The asset id is not valid")
    store = _state(container)
    asset = store.visible_asset(container.settings, auth.principal, asset_id)
    data = store.blobs[asset_id]
    disposition = "attachment" if download else "inline"
    headers = {
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'{disposition}; filename="{asset["filename"]}"',
        "Cache-Control": "private, max-age=0, no-store",
    }
    range_header = request.headers.get("range")
    if range_header:
        parsed = _parse_range(range_header, len(data))
        if parsed is None:
            return Response(
                status_code=416,
                content=b"",
                headers={**headers, "Content-Range": f"bytes */{len(data)}"},
            )
        start, end = parsed
        chunk = data[start : end + 1]
        return Response(
            status_code=206,
            content=chunk,
            media_type=asset["media_type"],
            headers={
                **headers,
                "Content-Range": f"bytes {start}-{end}/{len(data)}",
                "Content-Length": str(len(chunk)),
            },
        )
    return Response(
        status_code=200,
        content=data,
        media_type=asset["media_type"],
        headers={**headers, "Content-Length": str(len(data))},
    )


@router.get("/assets/{asset_id}/inspection")
def fake_inspect_asset(
    asset_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if not UUID_V4.match(asset_id):
        raise ApiError(422, "INVALID_INPUT", "The asset id is not valid")
    store = _state(container)
    asset = store.visible_asset(container.settings, auth.principal, asset_id)
    metadata: dict[str, Any] = {
        "format": asset["format"],
        "media_type": asset["media_type"],
        "bytes": asset["bytes"],
        "sha256": asset["sha256"],
    }
    if asset["format"] == "png":
        metadata.update({"width": 8, "height": 8})
    elif asset["format"] == "wav":
        metadata.update(
            {"duration_seconds": 0.25, "sample_rate": 8000, "channels": 1, "peak": 12000}
        )
    elif asset["format"] == "glb":
        metadata.update({"primitive_count": 1, "bounds": [[0, 0, 0], [1, 1, 0]]})
    elif asset["format"] == "voxel-json":
        metadata.update({"dimensions": [2, 2, 2], "occupied": 1, "representation": "surface"})
    previews = [
        {
            "kind": "waveform" if asset["format"] in {"wav", "ogg"} else "image",
            "asset_id": preview["id"],
            "content_url": f"/v1/assets/{preview['id']}/content",
        }
        for preview in store.assets.values()
        if preview["role"] == "preview" and asset_id in preview["parent_asset_ids"]
    ]
    if asset["format"] == "png":
        previews.append(
            {
                "kind": "image",
                "asset_id": asset_id,
                "content_url": f"/v1/assets/{asset_id}/content",
            }
        )
    return {"asset_id": asset_id, "metadata": metadata, "previews": previews}


def build_fake_router() -> APIRouter:
    combined = APIRouter()
    combined.include_router(session_router)
    combined.include_router(router)
    return combined
