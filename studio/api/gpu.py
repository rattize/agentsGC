"""GPU status endpoint (``/v1/gpu``)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from studio.api.deps import AuthContext, get_container, require_scope
from studio.core.container import Container
from studio.core.schema import validate

router = APIRouter(prefix="/v1", tags=["gpu"])

DEFAULTS: dict[str, Any] = {
    "state": "OFFLINE",
    "simulated": False,
    "device_uuid": None,
    "total_mib": None,
    "free_mib": None,
    "temperature_c": None,
    "external_compute_count": None,
    "observed_at": None,
    "active_job_id": None,
    "reason": None,
}


def normalise_gpu(raw: Any) -> dict[str, Any]:
    document = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key in DEFAULTS:
            if key in raw:
                document[key] = raw[key]
    try:
        validate("Gpu", document)
    except Exception:
        return dict(DEFAULTS)
    return document


@router.get("/gpu")
async def get_gpu_status(
    auth: AuthContext = Depends(require_scope("read")),
    container: Container = Depends(get_container),
) -> dict[str, Any]:
    if container.runtime_degraded:
        document = dict(DEFAULTS)
        document["state"] = (
            "QUARANTINED" if container.runtime_error == "CLEANUP_UNVERIFIED" else "OFFLINE"
        )
        document["simulated"] = bool(container.settings.runtime.get("simulated", False))
        document["device_uuid"] = container.settings.runtime.get("device_uuid")
        document["reason"] = container.runtime_error
        return document
    try:
        raw = await container.runtime.status()
    except Exception:
        document = dict(DEFAULTS)
        document["reason"] = "runtime_unavailable"
        return document
    document = normalise_gpu(raw)
    active_job_id = document.get("active_job_id")
    if active_job_id:
        with container.db.connect() as connection:
            row = connection.execute(
                "SELECT project_id FROM jobs WHERE id = ?", (active_job_id,)
            ).fetchone()
        if row is None or not container.settings.may_read(auth.principal, row["project_id"]):
            document["active_job_id"] = None
    return document
