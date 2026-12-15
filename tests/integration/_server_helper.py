"""Real-server subprocess helper for the W6 process-level regressions.

This module is not collected by pytest (no ``test_`` prefix).  It is invoked as::

    python -m tests.integration._server_helper serve <data-dir> <config> <port>

``port`` may be ``0``; the helper prints one JSON line with the OS-assigned
port once the ASGI lifespan has started.  The parent kills the process with
SIGKILL for the restart scenario, so no application code is imported by the
parent test process beyond the shared support helpers.

When ``CREATION_TEST_LOADING_BARRIER`` points at a file the mock adapter's
``load`` is held until that file is removed.  This is the only test seam used
by the process helper; it exists so a real REST client can observe the durable
``LOADING`` state before the worker is killed.

``CREATION_TEST_PUBLISH_BARRIER`` holds the real ``AssetRepository.publish_success``
call in the success-publication thread until the file is removed.  It exists so
the graceful-hand-off regression can prove that a first process releases the
data-root lock while its publication writer is still blocked, and that the old
writer cannot commit after a second real process acquired the store.

``CREATION_TEST_SHUTDOWN_FILE`` asks the helper to set uvicorn's
``should_exit`` flag, which runs the same graceful ASGI lifespan shutdown a
``SIGTERM`` to a real service triggers.  The helper runs uvicorn on a worker
thread (the parent needs the ready line), so uvicorn's own signal handlers are
not installed; the file is the equivalent operator action for this fixture.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path


def _hold_loading(barrier: Path) -> None:
    from studio.backends.mock import MockAdapter

    original_load = MockAdapter.load

    async def load(self, plan):  # type: ignore[no-untyped-def]
        barrier.write_text("entered", encoding="utf-8")
        while barrier.exists():
            await asyncio.sleep(0.02)
        await original_load(self, plan)

    MockAdapter.load = load  # type: ignore[method-assign]


def _hold_publication(barrier: Path) -> None:
    from studio.core.assets import AssetRepository

    original_publish = AssetRepository.publish_success

    def publish_success(self, **kwargs):  # type: ignore[no-untyped-def]
        barrier.write_text("entered", encoding="utf-8")
        while barrier.exists():
            time.sleep(0.02)
        return original_publish(self, **kwargs)

    AssetRepository.publish_success = publish_success  # type: ignore[method-assign]


def serve(data_dir: Path, config_path: Path, port: int) -> int:
    import uvicorn

    from studio.app import create_app

    barrier = os.environ.get("CREATION_TEST_LOADING_BARRIER")
    if barrier:
        _hold_loading(Path(barrier))
    publish_barrier = os.environ.get("CREATION_TEST_PUBLISH_BARRIER")
    if publish_barrier:
        _hold_publication(Path(publish_barrier))

    app = create_app(data_dir=data_dir, config_path=config_path, profile="mock")
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        if not thread.is_alive():
            break
        time.sleep(0.02)
    if not server.started:
        print(json.dumps({"ready": False}), flush=True)
        return 1
    actual = int(server.servers[0].sockets[0].getsockname()[1])
    print(json.dumps({"ready": True, "port": actual}), flush=True)
    shutdown = os.environ.get("CREATION_TEST_SHUTDOWN_FILE")
    # The parent drives the graceful stop; keep the main thread alive while the
    # uvicorn thread owns the event loop.
    while thread.is_alive():
        if shutdown and Path(shutdown).exists() and not server.should_exit:
            server.should_exit = True
        thread.join(timeout=0.05)
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "serve":
        print("usage: _server_helper serve <data-dir> <config> <port>", file=sys.stderr)
        return 2
    data_dir = Path(argv[1])
    config_path = Path(argv[2])
    port = int(argv[3])
    return serve(data_dir, config_path, port)


if __name__ == "__main__":  # pragma: no cover - subprocess entry point
    raise SystemExit(main(sys.argv[1:]))
