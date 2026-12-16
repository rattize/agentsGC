"""Exercise native cleanup recovery in disposable Core instances."""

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
from studio.storage import objects as storage
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    _build_app,
    _client,
    _snapshot,
    _submit_async,
    _wait_terminal_async,
)

FENCE = "ab01-native"


async def run_owner(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    lease = store.native_dir / FENCE
    rmdir = os.rmdir

    def die_at_final_removal(path, *, dir_fd=None):
        if Path(path) == lease:
            assert lease.is_dir() and not list(lease.iterdir())
            print("native worker reaped, marker removed, lease directory still exists", flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
        return rmdir(path, dir_fd=dir_fd)

    async with app.router.lifespan_context(app):
        worker = await spawn_worker(
            store.new_staging(FENCE),
            [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps([["accepted", "78"]]), "0"],
        )
        with patch.object(os, "rmdir", die_at_final_removal):
            await worker.wait()


def restart_during_cleanup() -> None:
    with tempfile.TemporaryDirectory(prefix="creation-ab01-") as directory:
        root = Path(directory)
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "owner", str(root)],
            capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == -signal.SIGKILL, (result.stdout, result.stderr)
        print(result.stdout.strip(), flush=True)
        next_core = _build_app(root).state.container
        lease = next_core.objects.native_dir / FENCE
        assert lease.is_dir() and not list(lease.iterdir())
        started = time.monotonic()
        try:
            next_core.acquire_store()
        except storage.StorageError as error:
            assert error.code == "CLEANUP_UNVERIFIED", error.code
            print(f"fresh Core refused store: {error.code} after {time.monotonic() - started:.2f}s")
        else:
            next_core.release_store()
            raise AssertionError("AB01 did not reproduce: the fresh Core acquired the store")


async def cleanup_after_multiple_failures(root: Path) -> None:
    app = _build_app(root)
    core = app.state.container
    store = core.objects
    original_remove = storage._force_rmtree
    lease = None
    failing = True
    attempts = 0

    def intermittent_remove(path):
        nonlocal attempts
        if path == lease:
            attempts += 1
            if failing:
                raise OSError(errno.EMFILE, "fixture cleanup failure")
        return original_remove(path)

    async def run(plan, _emit):
        nonlocal lease
        lease = store.native_dir / plan.fence
        payload = json.dumps([["accepted", "78"], ["inputs/invalid", "79"]])
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", FRAME_WRITER, payload, "0"],
        )
        await worker.wait()
        raise AssertionError("invalid native frame should fail")

    with patch.object(core.adapters["mock"], "run", run):
        async with app.router.lifespan_context(app), _client(app) as api:
            with patch.object(storage, "_force_rmtree", intermittent_remove):
                job = await _submit_async(api, "ab02-native-cleanup")
                final = await _wait_terminal_async(api, job)
                await asyncio.wait_for(core.dispatcher.drain(), timeout=5)
                assert final["state"] == "FAILED" and final["error"]["code"] == "CLEANUP_UNVERIFIED"
                assert final["artifact_ids"] == []
                assert lease is not None and lease.is_dir()
                assert attempts >= 3, attempts
                failed_attempts = attempts
                failing = False
                for _ in range(3):
                    await core.dispatcher.tick()
                    await asyncio.wait_for(core.dispatcher.drain(), timeout=5)
                occupied = [slot for slot, owner, _ in _snapshot(root / "data")["slots"] if owner == job]
                assert attempts == failed_attempts and occupied and store.reserved_bytes > 0
                print(
                    f"{failed_attempts} failed cleanup attempts; no retry across 3 ticks; "
                    f"reservation={store.reserved_bytes} B; occupied={occupied}", flush=True,
                )
                await store.stop_native_async(lease.name)
                store.cleanup_staging(lease.name)
                assert not lease.exists() and store.reserved_bytes == 0
                await core.dispatcher.tick()
                await asyncio.wait_for(core.dispatcher.drain(), timeout=5)
                assert not any(owner == job for _, owner, _ in _snapshot(root / "data")["slots"])
                print("explicit cleanup released the reservation and let the next tick free the slot")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "owner":
        asyncio.run(run_owner(Path(sys.argv[2])))
    elif len(sys.argv) > 1 and sys.argv[1] == "retry":
        with tempfile.TemporaryDirectory(prefix="creation-ab02-") as directory:
            asyncio.run(cleanup_after_multiple_failures(Path(directory)))
    else:
        restart_during_cleanup()
