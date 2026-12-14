"""Subprocess helper for the store-lock regression.

Not collected by pytest (no ``test_`` prefix).  It is invoked as::

    python -m tests.core._storelock_helper hold <data-dir>
    python -m tests.core._storelock_helper serve <data-dir>
    python -m tests.core._storelock_helper recover <data-dir> <job-id>

``hold`` opens a real Container (which owns the data root), seeds one RUNNING
job with an assigned slot and a partial staging directory, then sleeps until it
is killed.  ``serve`` exercises the ASGI lifespan, which must refuse startup.
``recover`` opens the root again after the holder was killed and reports the
recovered state.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch

from tests.core.fakes import FakeAdapter, FakeRuntime, seed_job


def _container(data_dir: Path):
    from studio.core.clock import FakeClock
    from studio.core.config import load_settings
    from studio.core.container import Container

    settings = load_settings(
        config_path=Path("missing.yaml"), profile="mock", data_dir=data_dir
    )
    runtime = FakeRuntime()
    adapter = FakeAdapter()
    with patch("studio.core.container.build_adapters", lambda _settings: {"mock": adapter}):
        with patch("studio.core.container.build_runtime", lambda _settings, _a: runtime):
            container = Container(settings, clock=FakeClock())
    container.start()
    return container


def hold(data_dir: Path) -> int:
    container = _container(data_dir)
    fence = str(uuid.uuid4())
    job_id = seed_job(container, state="RUNNING", fence=fence, slot_id="cpu:0")
    staging = container.objects.new_staging(fence)
    (staging / "partial.bin").write_bytes(b"partial")
    print(json.dumps({"ready": True, "job_id": job_id, "fence": fence}), flush=True)
    while True:
        time.sleep(1)


def serve(data_dir: Path) -> int:
    from fastapi.testclient import TestClient

    from studio.app import create_app

    app = create_app(
        data_dir=data_dir, config_path=Path("missing.yaml"), profile="mock"
    )
    with TestClient(app):
        # Reaching this line means the second Core served despite the lock.
        print("SERVED", flush=True)
    return 0


def recover(data_dir: Path, job_id: str) -> int:
    container = _container(data_dir)
    document = container.jobs.public(job_id)
    with container.db.connect() as connection:
        assigned = connection.execute(
            "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
        ).fetchone()[0]
    print(
        json.dumps(
            {
                "state": None if document is None else document["state"],
                "error": None if document is None else document["error"],
                "slots_assigned": int(assigned),
                "staging": sorted(path.name for path in container.objects.staging_dir.iterdir()),
            }
        ),
        flush=True,
    )
    container.close()
    return 0


def main(argv: list[str]) -> int:
    mode = argv[0]
    data_dir = Path(argv[1])
    if mode == "hold":
        return hold(data_dir)
    if mode == "serve":
        return serve(data_dir)
    if mode == "recover":
        return recover(data_dir, argv[2])
    print(f"unknown mode {mode}", file=sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover - subprocess entry point
    raise SystemExit(main(sys.argv[1:]))
