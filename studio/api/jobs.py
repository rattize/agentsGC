"""Job endpoints (``/v1/jobs``)."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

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

router = APIRouter(prefix="/v1", tags=["jobs"])

IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
SUBMIT_IO = "jobs:submit"
JOB_STATES = frozenset(
    {
        "QUEUED",
        "PREPARING",
        "LOADING",
        "RUNNING",
        "POST_PROCESSING",
        "CANCELLING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
        "INTERRUPTED",
    }
)


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if key is None or not IDEMPOTENCY_KEY.match(key):
        raise ApiError(422, "INVALID_INPUT", "Idempotency-Key is required")
    return key


@router.post("/jobs")
async def submit_job(
    request: Request,
    auth: AuthContext = Depends(require_scope("generate")),
    container: Container = Depends(get_container),
) -> JSONResponse:
    key = _idempotency_key(request)
    payload = await read_json(
        request, "JobSubmit", limit=container.settings.limits.json_body_bytes
    )
    job = await container.store_io.run(
        SUBMIT_IO, container.jobs.submit, auth.principal, payload, key
    )
    return JSONResponse(
        job, status_code=202, headers={"Location": f"/v1/jobs/{job['id']}"}
    )


@router.get("/jobs")
def list_jobs(
    project_id: str = Query(...),
    state: str | None = Query(None),
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None, max_length=1024),
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    ensure_project(container.settings, auth.principal, project_id)
    if state is not None and state not in JOB_STATES:
        raise ApiError(422, "INVALID_INPUT", "state is not recognised")
    return container.jobs.list(auth.principal, project_id, state, limit, cursor)


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(job_id, "job_id")
    return container.jobs.get(auth.principal, job_id)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    auth: AuthContext = Depends(require_scope("generate")),
    container: Container = Depends(get_container),
) -> dict[str, object]:
    validate_uuid(job_id, "job_id")
    job = container.jobs.request_cancel(auth.principal, job_id)
    container.dispatcher.wake()
    return job
