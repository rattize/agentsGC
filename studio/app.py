"""ASGI application factory.

``create_app`` is the composition root used by uvicorn, tests and the CLI:

    CREATION_DATA_DIR=var CREATION_CONFIG=config/studio.yaml \
    CREATION_PROFILE=mock uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from studio.api import build_router
from studio.api.errors import ApiError, install_error_handlers, install_middleware
from studio.api.fake import build_fake_router
from studio.contracts.runtime import RuntimeFault
from studio.core.config import ConfigError, Settings, load_settings
from studio.core.container import Container
from studio.core.storelock import StoreLocked

logger = logging.getLogger("studio.app")


def _web_dist() -> Path:
    override = os.environ.get("CREATION_WEB_DIST")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[1] / "web" / "dist"


def _install_web(application: FastAPI, dist: Path) -> None:
    """Serve the built browser client from the same origin as ``/v1``.

    The API routes are registered first, so ``/v1`` is never shadowed.  Unknown
    API paths keep the JSON error envelope; everything else falls back to the
    SPA entry point.
    """
    if not dist.is_dir():
        return
    assets = dist / "assets"
    if assets.is_dir():
        application.mount("/assets", StaticFiles(directory=assets), name="web-assets")
    index = dist / "index.html"
    root = dist.resolve()

    @application.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        if path == "v1" or path.startswith("v1/"):
            raise ApiError(404, "NOT_FOUND", "The requested resource was not found")
        if path:
            candidate = (dist / path).resolve()
            if root in candidate.parents and candidate.is_file():
                return FileResponse(candidate)
        if index.is_file():
            return FileResponse(index)
        raise ApiError(404, "NOT_FOUND", "The requested resource was not found")


def create_app(*, data_dir: Path, config_path: Path, profile: str) -> FastAPI:
    """Build an application for one profile.

    The factory performs no I/O beyond reading the configuration file; database
    migrations, catalog synchronisation and runtime startup happen in the ASGI
    lifespan.
    """
    settings: Settings = load_settings(
        config_path=Path(config_path), profile=profile, data_dir=Path(data_dir)
    )
    container = Container(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # Startup order from docs/GPU_LIFECYCLE.md: acquire the data-root
        # lifetime lock before migrations, workers or recovery, then verify and
        # reclaim managed workers, then reconcile staging and mark interrupted
        # jobs, then release slots and start dispatching.
        try:
            container.acquire_store()
        except StoreLocked:
            # A second Core on the same data root must not touch the store.
            # Log only a sanitised code: no host path, config or credentials.
            logger.warning("startup refused code=STORE_LOCKED")
            raise
        try:
            bindings_valid = True
            try:
                container.validate_backend_bindings()
            except ConfigError:
                # Invalid ownership bindings must fail closed for GPU work but
                # keep CPU/mock service available for the operator to diagnose.
                # Runtime is never started: no start, stop, reclaim or cgroup
                # query touches a unit that could not be attributed.
                container.mark_runtime_degraded("INTERNAL")
                container.invalidate_gpu_backends()
                bindings_valid = False
            if bindings_valid:
                try:
                    await container.runtime.start()
                except RuntimeFault as fault:
                    # A refused start cannot own, observe or reclaim any GPU
                    # worker: keep every GPU backend unprobed and unavailable
                    # instead of issuing authenticated health requests against
                    # a configuration Runtime already rejected (S02).
                    container.mark_runtime_degraded(fault.code)
                    container.invalidate_gpu_backends()
                except Exception:
                    container.mark_runtime_degraded("INTERNAL")
                    container.invalidate_gpu_backends()
            container.start()
            await container.refresh_availability()
            container.dispatcher.start()
        except BaseException:
            # Failed startup releases the store lock and any runtime resources
            # so an operator can retry immediately.
            try:
                await container.runtime.close()
            except Exception:
                pass
            container.close()
            raise
        try:
            yield
        finally:
            # Stop scheduling and let the dispatcher settle its tasks and
            # tracked filesystem I/O *before* the data-root lock is released,
            # so the next owner never observes a half-written staging tree or
            # a writer that could still commit (T01).
            async def shutdown() -> None:
                try:
                    await container.dispatcher.close()
                finally:
                    try:
                        await container.runtime.close()
                    except Exception:
                        pass
                await container.store_io.wait(None)
                container.close()

            closing = asyncio.create_task(shutdown())
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await asyncio.shield(closing)
                raise

    application = FastAPI(
        title="Creation Studio API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.state.container = container
    install_error_handlers(application)
    install_middleware(
        application,
        json_limit=settings.limits.json_body_bytes,
        upload_limit=settings.limits.upload_bytes,
        allowed_hosts=settings.allowed_hosts,
    )
    application.include_router(
        build_fake_router() if profile == "fake-api" else build_router()
    )
    _install_web(application, _web_dist())
    return application


def _default_app() -> FastAPI:
    return create_app(
        data_dir=Path(os.environ.get("CREATION_DATA_DIR", "var")),
        config_path=Path(os.environ.get("CREATION_CONFIG", "config/studio.yaml")),
        profile=os.environ.get("CREATION_PROFILE", "mock"),
    )


app = _default_app()


def main() -> None:  # pragma: no cover - process entry point
    import uvicorn

    uvicorn.run(
        "studio.app:app",
        host=os.environ.get("CREATION_HOST", "127.0.0.1"),
        port=int(os.environ.get("CREATION_PORT", "8765")),
        workers=1,
    )


if __name__ == "__main__":  # pragma: no cover
    main()
