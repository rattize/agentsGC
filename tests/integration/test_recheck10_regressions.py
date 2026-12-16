"""Native cleanup and disk capacity regressions using disposable stores."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import resource
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from studio.storage import objects as storage
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    _build_app,
    _client,
    _submit_async,
    _wait_terminal_async,
)


async def _spawn_frames(staging, frames):
    return await spawn_worker(
        staging, [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"]
    )


@pytest.mark.parametrize("case", ["invalid", "partial-removal", "after-placement", "failed-launch"])
async def test_aa01_real_emfile_keeps_cleanup_retryable_without_restart(tmp_path, case):
    fixture = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, case, str(tmp_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(fixture.communicate(), 20)
        assert fixture.returncode == 0, stderr.decode()
        assert stdout.decode().strip() == f"cleaned {case}"
    finally:
        if fixture.returncode is None:
            fixture.kill()
            await fixture.wait()


async def _exercise_cleanup(root: Path, case: str) -> None:
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, hard))
    app = _build_app(root)
    store = app.state.container.objects
    fence = "aa01-native"
    lease = store.native_dir / fence
    output = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fence)
    remove = storage._force_rmtree
    cleanup_failed = False

    def exhaust_on_first_cleanup(path):
        nonlocal cleanup_failed
        if path != output or cleanup_failed:
            return remove(path)
        if case in ("invalid", "partial-removal"):
            assert (output / "accepted").read_bytes() == b"x"
        if case == "partial-removal":
            # A recursive removal can unlink the on-disk proof before a
            # later directory open fails. The retry still knows who stopped.
            (output / ".reaped").unlink()
        held = []
        try:
            try:
                while True:
                    held.append(os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC))
            except OSError as exc:
                assert exc.errno == errno.EMFILE
            try:
                remove(path)
            except OSError as exc:
                assert exc.errno == errno.EMFILE
                cleanup_failed = True
                raise
            raise AssertionError("cleanup did not observe real FD exhaustion")
        finally:
            for fd in held:
                os.close(fd)

    async with app.router.lifespan_context(app):
        staging = store.new_staging(fence)
        with patch.object(storage, "_force_rmtree", exhaust_on_first_cleanup):
            frames = [["accepted", "78"]]
            if case in ("invalid", "partial-removal"):
                frames.append(["inputs/invalid", "79"])
            if case == "failed-launch":
                with (
                    patch.object(Path, "touch", side_effect=OSError(errno.ENOSPC, "fixture")),
                    pytest.raises(RuntimeFault) as fault,
                ):
                    await _spawn_frames(staging, frames)
                assert fault.value.code == "DISK_FULL"
            else:
                worker = await _spawn_frames(staging, frames)
                with pytest.raises(RuntimeFault) as fault:
                    await asyncio.wait_for(worker.wait(), 5)
                assert fault.value.code == "INTERNAL"

            assert cleanup_failed and output.is_dir()
            assert store._native_output[fence] == output
            assert store.native_active and store.reserved_bytes > 0
            assert store.capacity_used() == store.reserved_bytes

            if case == "after-placement":
                assert (staging / "accepted").read_bytes() == b"x"
                assert await asyncio.wait_for(worker.wait(), 5) == 0
                assert (staging / "accepted").read_bytes() == b"x"
            else:
                await asyncio.wait_for(store.stop_native_async(fence), 5)

            assert fence not in store._native_output
            assert not lease.exists() and not output.exists() and not store.native_active
            assert store.reserved_bytes == 0
            store.cleanup_staging(fence)
            assert not list(store.native_dir.iterdir())
            assert not list(store.staging_dir.iterdir())
            assert store.usage() == 0
    print(f"cleaned {case}")


@pytest.mark.parametrize("error", [errno.ENOSPC, errno.EDQUOT], ids=["enospc", "edquot"])
@pytest.mark.parametrize("stage", ["lease", "mkdir", "open", "write", "placement"])
async def test_aa02_native_capacity_errors_are_reported_and_reclaimed_via_rest(
    tmp_path, monkeypatch, stage, error
):
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    native = None
    injected = False
    mkdir, touch, open_entry = Path.mkdir, Path.touch, os.open
    write, place = storage._write_all, storage._rename_native_noreplace

    def disk_full():
        nonlocal injected
        injected = True
        raise OSError(error, "injected fixture capacity error")

    def make_directory(path, *args, **kwargs):
        if native is not None and path == native / "nested":
            disk_full()
        return mkdir(path, *args, **kwargs)

    def make_lease(path, *args, **kwargs):
        if native is not None and path == native / ".active":
            disk_full()
        return touch(path, *args, **kwargs)

    def open_frame(path, flags, *args, **kwargs):
        if native is not None and path == native / "nested/artifact" and flags & os.O_CREAT:
            disk_full()
        return open_entry(path, flags, *args, **kwargs)

    def write_frame(fd, data):
        if native is not None and os.readlink(f"/proc/self/fd/{fd}") == str(native / "nested/artifact"):
            disk_full()
        return write(fd, data)

    def place_frame(source, destination, name):
        if name == "artifact":
            disk_full()
        return place(source, destination, name)

    async def native_run(plan, _emit):
        nonlocal native
        native = store.native_dir / plan.fence
        worker = await _spawn_frames(plan.staging, [["nested/artifact", "78"]])
        await worker.wait()
        raise AssertionError("the capacity error should fail the native job")

    def install_patch():
        if stage == "lease":
            monkeypatch.setattr(Path, "touch", make_lease)
        elif stage == "mkdir":
            monkeypatch.setattr(Path, "mkdir", make_directory)
        elif stage == "open":
            monkeypatch.setattr(os, "open", open_frame)
        elif stage == "write":
            monkeypatch.setattr(storage, "_write_all", write_frame)
        else:
            monkeypatch.setattr(storage, "_rename_native_noreplace", place_frame)

    monkeypatch.setattr(core.adapters["mock"], "run", native_run)
    async with app.router.lifespan_context(app), _client(app) as api:
        install_patch()
        job_id = await _submit_async(api, f"aa02-{stage}-{error}")
        final = await _wait_terminal_async(api, job_id)
        assert injected
        assert final["state"] == "FAILED" and final["error"]["code"] == "DISK_FULL"
        assert final["artifact_ids"] == []
        await core.dispatcher.drain()
        assert store.reserved_bytes == 0 and not store.native_active
        assert not list(store.staging_dir.iterdir()) and not list(store.native_dir.iterdir())
        assert store.usage() == 0


if __name__ == "__main__":
    asyncio.run(_exercise_cleanup(Path(sys.argv[2]), sys.argv[1]))
