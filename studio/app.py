"""ASGI application factory.

``create_app`` is the composition root used by uvicorn, tests and the CLI:

    CREATION_DATA_DIR=var CREATION_CONFIG=config/studio.yaml \
    CREATION_PROFILE=mock uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from studio.api import build_router
from studio.api.errors import install_error_handlers, install_middleware
from studio.api.fake import build_fake_router
from studio.contracts.runtime import RuntimeFault
from studio.core.config import Settings, load_settings
from studio.core.container import Container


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
        # Startup order from docs/GPU_LIFECYCLE.md: acquire the host lock and
        # verify/reclaim managed workers first, then reconcile staging and mark
        # interrupted jobs, then release slots and start dispatching.
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            await container.runtime.start()
        except RuntimeFault as fault:
            container.mark_runtime_degraded(fault.code)
        except Exception:
            container.mark_runtime_degraded("INTERNAL")
        container.start()
        container.dispatcher.start()
        try:
            yield
        finally:
            await container.dispatcher.close()
            try:
                await container.runtime.close()
            except Exception:
                pass
            container.close()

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
        allowed_hosts=tuple(str(host) for host in settings.raw.get("allowed_hosts", ())),
    )
    application.include_router(
        build_fake_router() if profile == "fake-api" else build_router()
    )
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
