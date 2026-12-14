"""HTTP API package.

``build_router`` wires the real control plane.  ``build_fake_router`` wires the
test-only contract-shaped fixture API used by client development.
"""

from __future__ import annotations

from fastapi import APIRouter

from studio.api import assets, catalog, gpu, jobs, projects, session


def build_router() -> APIRouter:
    router = APIRouter()
    router.include_router(session.router)
    router.include_router(projects.router)
    router.include_router(catalog.router)
    router.include_router(gpu.router)
    router.include_router(jobs.router)
    router.include_router(assets.router)
    return router
