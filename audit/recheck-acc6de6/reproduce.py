"""Exercise native error paths in disposable stores."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import resource
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from studio.backends.paths import spawn_worker
from studio.storage import objects as storage
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER, _build_app, _client, _submit_async, _wait_terminal_async,
)


async def spawn(staging: Path, frames):
    return await spawn_worker(
        staging, [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"]
    )


async def native_target_creation_reports_invalid(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    target = None
    original = os.open
    seen = False

    def open_target(path, flags, *args, **kwargs):
        nonlocal seen
        if path == target and flags & os.O_CREAT:
            seen = True
            raise OSError(errno.ENOSPC, "fixture cannot create file")
        return original(path, flags, *args, **kwargs)

    async def native_run(plan, _emit):
        nonlocal target
        target = store.native_dir / plan.fence / "nested" / "artifact"
        worker = await spawn(plan.staging, [["nested/artifact", "78"]])
        await worker.wait()
        raise AssertionError("expected the worker output to fail")

    app.state.container.adapters["mock"].run = native_run
    async with app.router.lifespan_context(app), _client(app) as api:
        with patch.object(os, "open", open_target):
            job = await _submit_async(api, "audit-native-full")
            result = await _wait_terminal_async(api, job)
        assert seen and result["state"] == "FAILED" and result["error"]["code"] == "ARTIFACT_INVALID"
        assert result["artifact_ids"] == []
        await app.state.container.dispatcher.drain()
        assert not list(store.staging_dir.iterdir()) and not list(store.native_dir.iterdir())
        assert store.reserved_bytes == 0
        print("native output open ENOSPC: REST FAILED/ARTIFACT_INVALID; reservation reclaimed")


async def native_cleanup_retry_loses_directory(root: Path) -> None:
    app = _build_app(root)
    store = app.state.container.objects
    fence = "audit-native-unswept"
    output = store.native_dir / fence
    original = storage._force_rmtree
    injected = False

    def fail_removal_once(path):
        nonlocal injected
        if path == output and not injected:
            assert (output / "accepted").read_bytes() == b"x"
            injected = True
            opened = []
            try:
                while True:
                    try:
                        opened.append(os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC))
                    except OSError as exc:
                        assert exc.errno == errno.EMFILE
                        break
                return original(path)
            finally:
                for fd in opened:
                    os.close(fd)
        return original(path)

    async with app.router.lifespan_context(app):
        staging = store.new_staging(fence)
        with patch.object(storage, "_force_rmtree", fail_removal_once):
            # Reject the second frame's path after persisting the first payload.
            worker = await spawn(staging, [["accepted", "78"], ["inputs/invalid", "79"]])
            try:
                await asyncio.wait_for(worker.wait(), 5)
            except OSError as exc:
                assert injected and exc.errno == errno.EMFILE
            else:
                raise AssertionError("expected the first cleanup attempt to fail")
            assert store.native_active
            await store.stop_native_async(fence)
            store.cleanup_staging(fence)
        assert not store.native_active and store.reserved_bytes == 0
        assert (output / "accepted").read_bytes() == b"x"
        assert store.usage() == 0
        print("one transient cleanup EMFILE: retry freed quota but left uncounted native payload")

    next_app = _build_app(root)
    async with next_app.router.lifespan_context(next_app):
        assert not output.exists()
        print("restart reclaimed the completed native lease and residual payload")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="creation-audit-acc6de6-") as directory:
        asyncio.run(native_target_creation_reports_invalid(Path(directory)))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, hard))
    try:
        with TemporaryDirectory(prefix="creation-audit-acc6de6-") as directory:
            asyncio.run(native_cleanup_retry_loses_directory(Path(directory)))
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
