"""Check native worker recovery boundaries in disposable stores."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from studio.backends.paths import spawn_worker
from studio.runtime.lock import HostLock
from studio.storage import objects as storage
from tests.integration.support import base_config
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    _build_app,
    _client,
    _snapshot,
    _submit_async,
    _wait_terminal_async,
)

FENCE = "ac01-before-supervisor"


async def crash_before_supervisor(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects

    async def before_spawn(*_args, **_kwargs):
        lease = store.native_dir / FENCE
        assert [entry.name for entry in lease.iterdir()] == [".active"]
        print("active lease created; supervisor spawn has not run", flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

    async with app.router.lifespan_context(app):
        with patch.object(storage, "_spawn_limited", before_spawn):
            await spawn_worker(store.new_staging(FENCE), [sys.executable, "-I", "-c", "pass"])


def restart_before_supervisor() -> None:
    with tempfile.TemporaryDirectory(prefix="creation-ac01-") as directory:
        root = Path(directory)
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "owner", str(root)],
            capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == -signal.SIGKILL, (result.stdout, result.stderr)
        print(result.stdout.strip(), flush=True)
        core = _build_app(root).state.container
        start = time.monotonic()
        try:
            core.acquire_store()
        except storage.StorageError as exc:
            assert exc.code == "CLEANUP_UNVERIFIED", exc.code
            print(f"successor refused store: {exc.code} after {time.monotonic() - start:.2f}s")
        else:
            core.release_store()
            raise AssertionError("AC01 did not reproduce")


async def recover_cpu_with_degraded_gpu(root: Path) -> None:
    lock_path = root / "fixture-gpu.lock"
    app = _build_app(root, config=base_config(runtime={"lock_path": str(lock_path)}))
    core = app.state.container
    dispatcher = core.dispatcher
    dispatcher.tick_seconds = 60
    store = core.objects
    original_remove = storage._force_rmtree
    ordinary_run = core.adapters["mock"].run
    lease = None
    failing = False
    fail_next = False

    def cleanup(path):
        if failing and path == lease:
            raise OSError(errno.EMFILE, "fixture cleanup failure")
        return original_remove(path)

    async def run(plan, emit):
        nonlocal fail_next, lease
        if not fail_next:
            return await ordinary_run(plan, emit)
        fail_next = False
        lease = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + plan.fence)
        payload = json.dumps([["accepted", "78"], ["inputs/invalid", "79"]])
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", FRAME_WRITER, payload, "0"],
        )
        await worker.wait()
        raise AssertionError("invalid native frame should fail")

    async def fail_and_recover(api, key):
        nonlocal fail_next, failing
        fail_next = failing = True
        try:
            job = await _submit_async(api, key)
            await dispatcher.tick()
            final = await _wait_terminal_async(api, job)
            assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
            assert final["artifact_ids"] == []
            await asyncio.wait_for(dispatcher.drain(), 5)
            assert lease is not None and lease.is_dir() and store.reserved_bytes > 0
        finally:
            failing = False
        for _ in range(3):
            await dispatcher.tick()
            await asyncio.wait_for(dispatcher.drain(), 5)
        assert not list(store.native_dir.iterdir()) and not list(store.staging_dir.iterdir())
        assert store.reserved_bytes == 0 and not dispatcher._io.pending_cleanup
        return job

    with (
        HostLock(lock_path),
        patch.object(core.adapters["mock"], "run", run),
        patch.object(storage, "_force_rmtree", cleanup),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            assert core.runtime_degraded and core.runtime_error == "CONFLICT"
            job = await fail_and_recover(api, "ac02-first-cleanup")
            occupied = [slot for slot, owner, _ in _snapshot(root / "data")["slots"] if owner == job]
            assert occupied == ["cpu:0"], occupied
            print(f"GPU degraded: native cleanup complete, reservation=0 B, retained={occupied}")
            following = await _submit_async(api, "ac02-after-cleanup")
            await dispatcher.tick()
            assert (await _wait_terminal_async(api, following))["state"] == "SUCCEEDED"
            print("subsequent CPU job succeeded using the remaining slot")
            second = await fail_and_recover(api, "ac02-second-cleanup")
            occupied = [slot for slot, owner, _ in _snapshot(root / "data")["slots"]
                        if owner in {job, second}]
            assert occupied == ["cpu:0", "cpu:1"], occupied
            queued = await _submit_async(api, "ac02-no-free-slot")
            for _ in range(3):
                await dispatcher.tick()
                await asyncio.wait_for(dispatcher.drain(), 5)
            assert core.jobs.state_of(queued) == "QUEUED"
            print(f"after second cleanup: retained={occupied}, following CPU job=QUEUED")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "owner":
        asyncio.run(crash_before_supervisor(Path(sys.argv[2])))
    elif len(sys.argv) > 1 and sys.argv[1] == "cpu":
        with tempfile.TemporaryDirectory(prefix="creation-ac02-") as directory:
            asyncio.run(recover_cpu_with_degraded_gpu(Path(directory)))
    else:
        restart_before_supervisor()
