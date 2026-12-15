"""Regression gates for audit/recheck-07fe934 using temporary stores."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import sqlite3
import sys
import threading

import pytest

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from tests.core.fakes import FakeRuntime, build_container
from tests.core.test_dispatch import _submit
from tests.core.test_recheck5_regressions import _short_busy_timeout
from tests.integration.test_recheck5_regressions import FRAME_WRITER, _build_app


@pytest.mark.parametrize(
    "failure",
    ["parent-swap", "same-name-replacement", "io-error", "collision", "earlier-parent-swap"],
)
async def test_y01_failed_native_batch_reclaims_only_its_own_entries(
    tmp_path, monkeypatch, failure
):
    app = _build_app(tmp_path)
    store = app.state.container.objects
    displaced = tmp_path / "displaced"
    replace = os.replace
    open_entry = os.open
    injected = False

    async with app.router.lifespan_context(app):
        staging = store.new_staging("y01-native")
        parent = staging / "parent"
        parent.mkdir()
        sentinel = parent / "existing"
        sentinel.write_bytes(fixtures.png_checkerboard())
        sentinel.chmod(0o640)
        second_parent = parent
        if failure == "earlier-parent-swap":
            second_parent = staging / "other"

        def displace_parent():
            nonlocal injected
            assert (parent / "first").read_bytes() == b"x"
            parent.rename(displaced)
            parent.mkdir()
            injected = True

        def replace_second(source, target, **kwargs):
            if target == "second" and kwargs.get("dst_dir_fd") is not None and not injected:
                displace_parent()
                if failure == "io-error":
                    replace(source, target, **kwargs)
                    raise OSError(errno.EIO, "fixture rename failure")
                if failure == "same-name-replacement":
                    # Free the name before recreating it, so the test also
                    # exercises pinning the original inode against reuse.
                    (displaced / "first").unlink()
                    (displaced / "first").write_bytes(b"replacement")
            return replace(source, target, **kwargs)

        def collide_on_open(name, flags, *args, **kwargs):
            if (
                name == "second" and flags & os.O_EXCL
                and kwargs.get("dir_fd") is not None and not injected
            ):
                displace_parent()
                (displaced / "second").write_bytes(b"collision")
            return open_entry(name, flags, *args, **kwargs)

        if failure == "collision":
            monkeypatch.setattr(os, "open", collide_on_open)
        else:
            monkeypatch.setattr(os, "replace", replace_second)

        frames = [["parent/first", "78"], [f"{second_parent.name}/second", "79"]]
        worker = await spawn_worker(
            staging, [sys.executable, "-I", "-c", FRAME_WRITER, json.dumps(frames), "0"]
        )
        with pytest.raises(RuntimeFault) as fault:
            await asyncio.wait_for(worker.wait(), 5)
        assert fault.value.code == "ARTIFACT_INVALID"
        assert injected
        assert not staging.exists()
        assert not list(store.native_dir.iterdir())
        assert not store.native_active and store.reserved_bytes == 0

    expected = {"existing": fixtures.png_checkerboard()}
    if failure == "same-name-replacement":
        expected["first"] = b"replacement"
    elif failure == "collision":
        expected["second"] = b"collision"
    assert {entry.name: entry.read_bytes() for entry in displaced.iterdir()} == expected
    assert (displaced / "existing").stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("barrier", ["release", "audit", "observation"])
async def test_y02_recovery_keeps_jobs_registered_during_its_pass(
    tmp_path, monkeypatch, barrier
):
    runtime = FakeRuntime()
    core = build_container(tmp_path, runtime=runtime)
    _short_busy_timeout(core)
    dispatcher = core.dispatcher
    entered, resume = threading.Event(), threading.Event()
    observed, resume_observation = asyncio.Event(), asyncio.Event()
    audit, release_slot, status = core.jobs.audit, core.jobs.release_slot, runtime.status

    def hold_write():
        if not entered.is_set():
            entered.set()
            assert resume.wait(8)

    def hold_audit(kind, **kwargs):
        if kind == "gpu_recovered":
            hold_write()
        return audit(kind, **kwargs)

    def hold_release(job_id):
        hold_write()
        return release_slot(job_id)

    async def hold_observation():
        snapshot = await status()
        if not observed.is_set():
            observed.set()
            await resume_observation.wait()
        return snapshot

    recovery = None
    try:
        first = _submit(core, "y02-recovery-first")
        second = _submit(core, "y02-recovery-second")
        older = core.jobs.claim("cpu", "cpu:0")
        newer = core.jobs.claim("cpu", "cpu:1")
        assert older is not None and older.job_id == first
        assert newer is not None and newer.job_id == second
        await dispatcher._fail_unverified(first, older.fence, "Fixture stop unverified")

        if barrier == "release":
            monkeypatch.setattr(core.jobs, "release_slot", hold_release)
        elif barrier == "audit":
            monkeypatch.setattr(core.jobs, "audit", hold_audit)
        else:
            monkeypatch.setattr(runtime, "status", hold_observation)

        recovery = asyncio.create_task(dispatcher._refresh_gpu_gate())
        if barrier == "observation":
            await asyncio.wait_for(observed.wait(), 3)
        else:
            assert await asyncio.to_thread(entered.wait, 3)
        await dispatcher._fail_unverified(second, newer.fence, "Fixture stop unverified")
        runtime.status_document["state"] = "QUARANTINED"
        resume.set()
        resume_observation.set()
        await asyncio.wait_for(asyncio.shield(recovery), 5)

        assert dispatcher._gpu_quarantined
        assert dispatcher._quarantined_jobs == {second}
        assert core.jobs.free_slots("cpu") == ["cpu:0"]
        await dispatcher._refresh_gpu_gate()
        assert core.jobs.free_slots("cpu") == ["cpu:0"]

        runtime.status_document["state"] = "IDLE"
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            await asyncio.wait_for(dispatcher._refresh_gpu_gate(), 3)
            assert dispatcher._gpu_quarantined
            assert dispatcher._quarantined_jobs == {second}
            assert core.jobs.free_slots("cpu") == ["cpu:0"]
            writer.rollback()

        await dispatcher.tick()
        await dispatcher.drain()
        assert not dispatcher._gpu_quarantined
        assert not dispatcher._quarantined_jobs
        assert core.jobs.free_slots("cpu") == ["cpu:0", "cpu:1"]
        assert core.jobs.public(second)["error"]["code"] == "CLEANUP_UNVERIFIED"
    finally:
        resume.set()
        resume_observation.set()
        if recovery is not None:
            await asyncio.gather(recovery, return_exceptions=True)
        await dispatcher.close()
        core.close()
