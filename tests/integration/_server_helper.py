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


def serve(data_dir: Path, config_path: Path, port: int) -> int:
    import uvicorn

    from studio.app import create_app

    barrier = os.environ.get("CREATION_TEST_LOADING_BARRIER")
    if barrier:
        _hold_loading(Path(barrier))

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
    # The parent terminates this process; keep the main thread alive while the
    # uvicorn thread owns the event loop.
    while thread.is_alive():
        thread.join(timeout=0.5)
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
