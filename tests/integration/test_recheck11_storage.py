"""Crash recovery of native leases during recursive storage cleanup."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress
from studio.storage import objects as storage
from tests.integration.support import OPERATOR
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER, _build_app, _client, _submit_async, _wait_terminal_async,
)

FENCE = "ab01-recovery"


async def _crash_core(root: Path, stage: str, *, startup: bool = False) -> None:
    app = _build_app(root)
    core = app.state.container
    store = core.objects
    metadata = root / "crashed-job.json"
    fence = json.loads(metadata.read_text())["fence"] if startup else None
    await_reap = storage._await_native_reap
    retire_lease = store._retire_native_lease
    rmdir = os.rmdir

    def die():
        print(stage, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)

    def die_after_verification(path):
        await_reap(path)
        if stage == "verified" and path == store.native_dir / fence:
            die()

    def die_after_retirement(path, target):
        retire_lease(path, target)
        if stage == "retired" and target == store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fence):
            assert not path.exists() and (target / ".reaped").is_file()
            die()

    def die_at_final_rmdir(path, *, dir_fd=None):
        if fence is not None:
            retired = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + fence)
            staging = store.staging_dir / fence
            if (stage == "removing" and Path(path) == retired) or (
                stage == "staging" and Path(path) == staging
            ):
                assert not list(Path(path).iterdir())
                die()
        return rmdir(path, dir_fd=dir_fd)

    async def run(plan, emit):
        nonlocal fence
        fence = plan.fence
        await emit(Progress(phase="RUNNING", stage="running", percent=10.0))
        metadata.write_text(json.dumps({"id": plan.job_id, "fence": fence}))
        worker = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", FRAME_WRITER,
                           json.dumps([["nested/accepted", "78"]]), "0"],
        )
        await worker.wait()
        pytest.fail("the Core should have been interrupted during native cleanup")

    core.adapters["mock"].run = run
    with (
        patch.object(storage, "_await_native_reap", die_after_verification),
        patch.object(store, "_retire_native_lease", die_after_retirement),
        patch.object(os, "rmdir", die_at_final_rmdir),
    ):
        async with app.router.lifespan_context(app), _client(app) as api:
            if startup:
                pytest.fail("the replacement Core should be interrupted during startup cleanup")
            await _submit_async(api, "ab01-native-in-flight")
            await asyncio.Event().wait()
    pytest.fail("the Core should have been interrupted at the selected boundary")


async def _kill_at_boundary(root: Path, stage: str, *, startup: bool = False) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, str(root), stage, "startup" if startup else "running",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 20)
        assert process.returncode == -signal.SIGKILL, stderr.decode()
        assert stdout.decode().strip() == stage
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("stage", ["verified", "retired", "removing"])
async def test_ab01_fresh_core_finishes_interrupted_cleanup(tmp_path, stage):
    await _kill_at_boundary(tmp_path, stage)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    job_id = json.loads((tmp_path / "crashed-job.json").read_text())["id"]
    assert list(store.native_dir.iterdir())
    async with app.router.lifespan_context(app), _client(app) as api:
        job = await api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert job.status_code == 200 and job.json()["state"] == "INTERRUPTED"
        assert job.json()["error"]["code"] == "RESTARTED" and job.json()["artifact_ids"] == []
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.capacity_used() == 0 and not store.native_active
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        following = await _submit_async(api, "ab01-after-recovery")
        assert (await _wait_terminal_async(api, following))["state"] == "SUCCEEDED"


async def test_ab01_startup_cleanup_can_be_interrupted_again(tmp_path):
    await _kill_at_boundary(tmp_path, "verified")
    await _kill_at_boundary(tmp_path, "removing", startup=True)
    app = _build_app(tmp_path)
    core = app.state.container
    store = core.objects
    saved = json.loads((tmp_path / "crashed-job.json").read_text())
    retired = store.native_dir / (storage.RETIRED_NATIVE_PREFIX + saved["fence"])
    assert retired.is_dir() and not list(retired.iterdir())
    # Stop again after the native proof is gone and staging has been emptied.
    # The database must retain the job and slot at that boundary too.
    await _kill_at_boundary(tmp_path, "staging", startup=True)
    assert core.jobs.public(saved["id"])["state"] == "RUNNING"
    assert core.jobs.free_slots("cpu") == ["cpu:1"]
    async with app.router.lifespan_context(app):
        assert not list(store.native_dir.iterdir())
        assert not list(store.staging_dir.iterdir())
        assert store.capacity_used() == 0
        assert core.jobs.public(saved["id"])["state"] == "INTERRUPTED"
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]


@pytest.mark.parametrize("evidence", ["absent", "locked"])
async def test_ab01_unverified_lease_prevents_startup(tmp_path, monkeypatch, evidence):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    lease = store.native_dir / FENCE
    lease.mkdir(parents=True)
    monkeypatch.setattr(storage, "NATIVE_REAP_TIMEOUT", 0.05)
    descriptor = None
    if evidence == "locked":
        descriptor = os.open(lease / ".reaped", os.O_CREAT | os.O_WRONLY, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        with pytest.raises(storage.StorageError) as fault:
            async with app.router.lifespan_context(app):
                pytest.fail("startup accepted an unverified lease")
        assert fault.value.code == "CLEANUP_UNVERIFIED"
        assert list(store.native_dir.iterdir()) == [lease]
    finally:
        if descriptor is not None:
            os.close(descriptor)


if __name__ == "__main__":
    asyncio.run(_crash_core(Path(sys.argv[1]), sys.argv[2], startup=sys.argv[3] == "startup"))
