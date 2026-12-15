"""Regression gates for audit/recheck-c74dff1, using local fixtures only."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sqlite3
import stat
import sys
import threading
from pathlib import Path

import pytest

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.core.container import Container
from studio.core.storelock import StoreLocked
from studio.storage import objects as objects_module
from studio.storage.objects import StorageError
from tests.core.fakes import FakeClock, build_container
from tests.core.test_dispatch import _submit
from tests.integration.support import OPERATOR, base_config
from tests.integration.test_recheck5_regressions import (
    FRAME_WRITER,
    MODEL,
    _assert_pid_gone,
    _build_app,
    _client,
    _submit_async,
)

PNG_79 = fixtures.png_checkerboard()

CRASH_WORKER = """
import os, sys, time
from pathlib import Path
leader_file, child_file = map(Path, sys.argv[1:])
if os.fork():
    target = leader_file
else:
    os.setsid()
    target = child_file
temp = target.with_suffix(".tmp")
temp.write_text(str(os.getpid()))
temp.rename(target)
time.sleep(30)
"""


@pytest.mark.parametrize("mode", ["wait", "cancel", "shutdown"])
async def test_w01_reader_holds_reservation_and_store_until_real_exit(
    tmp_path, monkeypatch, mode
):
    app = _build_app(tmp_path)
    core = app.state.container
    successor = Container(core.settings)
    fence = "w01-reader"
    target = core.objects.native_dir / fence / "nested"
    entered, resume = threading.Event(), threading.Event()
    mkdir = Path.mkdir
    fsync = os.fsync

    def hold_mkdir(path, *args, **kwargs):
        if path == target:
            entered.set()
            assert resume.wait(10)
        return mkdir(path, *args, **kwargs)

    def hold_fsync(descriptor):
        path = os.readlink(f"/proc/self/fd/{descriptor}")
        if path == str(target / "artifact"):
            entered.set()
            assert resume.wait(10)
        return fsync(descriptor)

    if mode == "wait":
        monkeypatch.setattr(Path, "mkdir", hold_mkdir)
    else:
        monkeypatch.setattr(os, "fsync", hold_fsync)
    monkeypatch.setattr(objects_module, "NATIVE_REAP_TIMEOUT", 0.05)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    waiter = closing = None
    try:
        staging = core.objects.new_staging(fence)
        process = await spawn_worker(
            staging, [sys.executable, "-I", "-c", FRAME_WRITER,
                      json.dumps([["nested/artifact", "78"]]), "0"],
        )
        waiter = asyncio.create_task(process.wait())
        assert await asyncio.to_thread(entered.wait, 3)
        reservation = core.objects.reserved_bytes
        if mode == "cancel":
            waiter.cancel()
        elif mode == "shutdown":
            closing = asyncio.create_task(lifespan.__aexit__(None, None, None))

        await asyncio.sleep(0.2)
        assert not waiter.done()
        assert closing is None or not closing.done()
        assert reservation > 0 and core.objects.reserved_bytes == reservation
        assert staging.is_dir()
        with pytest.raises(StoreLocked):
            successor.acquire_store()

        resume.set()
        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, 5)
            assert not staging.exists()
        else:
            code = await asyncio.wait_for(waiter, 5)
            if mode == "wait":
                assert code == 0
                assert (staging / "nested/artifact").read_bytes() == b"x"
            else:
                assert code in (0, -signal.SIGKILL)
        assert core.objects.reserved_bytes == 0
    finally:
        resume.set()
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await closing

    successor.start()
    try:
        assert not core.ownership.owned and successor.ownership.owned
        assert not target.exists()
        assert not list(successor.objects.native_dir.iterdir())
        assert not list(successor.objects.staging_dir.iterdir())
    finally:
        successor.close()


async def _crash_fixture(root: Path) -> None:
    app = _build_app(root)
    leader, child = root / "leader.pid", root / "child.pid"

    async def run(plan, _emit):
        process = await spawn_worker(
            plan.staging, [sys.executable, "-I", "-c", CRASH_WORKER, str(leader), str(child)]
        )
        async with asyncio.timeout(5):
            while not (leader.exists() and child.exists()):
                await asyncio.sleep(0.01)
        print(plan.job_id, flush=True)
        await process.wait()

    app.state.container.adapters["mock"].run = run
    async with app.router.lifespan_context(app), _client(app) as api:
        await _submit_async(api, "w02-crash-fixture")
        await asyncio.Event().wait()


async def test_w02_successor_reaps_worker_tree_after_core_sigkill(tmp_path):
    fixture = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, str(tmp_path), stdout=asyncio.subprocess.PIPE,
    )
    unrelated = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", "import time; time.sleep(30)", start_new_session=True,
    )
    pidfds = []
    try:
        job_id = (await asyncio.wait_for(fixture.stdout.readline(), 10)).decode().strip()
        assert job_id
        pids = [int((tmp_path / name).read_text()) for name in ("leader.pid", "child.pid")]
        for pid in pids:
            fd = os.pidfd_open(pid)
            pidfds.append(fd)
            signal.pidfd_send_signal(fd, 0)
        assert os.getsid(pids[0]) != os.getsid(pids[1])

        fixture.kill()
        assert await asyncio.wait_for(fixture.wait(), 5) == -signal.SIGKILL
        successor = _build_app(tmp_path)
        async with successor.router.lifespan_context(successor), _client(successor) as api:
            job = await api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
            assert job.status_code == 200 and job.json()["state"] == "INTERRUPTED"
            assert job.json()["artifact_ids"] == []
            for pid in pids:
                # The successor has already opened the store. Neither former
                # writer can still exist at the point of hand-off.
                with pytest.raises(ProcessLookupError):
                    os.kill(pid, 0)
            assert not list(successor.state.container.objects.native_dir.iterdir())
            assert not list(successor.state.container.objects.staging_dir.iterdir())
            assert unrelated.returncode is None
            os.kill(unrelated.pid, 0)
    finally:
        for process in (fixture, unrelated):
            if process.returncode is None:
                process.kill()
            await process.wait()
        for pidfd in pidfds:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            os.close(pidfd)


async def test_w02_unverified_lease_blocks_recovery_without_deleting_evidence(
    tmp_path, monkeypatch
):
    app = _build_app(tmp_path)
    core = app.state.container
    lease = core.objects.native_dir / "w02-unverified"
    lease.mkdir(parents=True)
    (lease / ".active").touch()
    staging = core.objects.staging_dir / lease.name
    staging.mkdir(parents=True)
    (staging / "artifact").write_bytes(b"x")
    monkeypatch.setattr(objects_module, "NATIVE_REAP_TIMEOUT", 0.05)

    with pytest.raises(StorageError) as error:
        async with app.router.lifespan_context(app):
            pytest.fail("Startup opened an unverified native store")
    assert error.value.code == "CLEANUP_UNVERIFIED"
    assert not core.ownership.owned
    assert (lease / ".active").exists()
    assert (staging / "artifact").read_bytes() == b"x"


@pytest.mark.parametrize("operation", ["begin_timeout", "fail_timeout", "finish_cancelled"])
async def test_w03_terminal_transition_retries_after_sqlite_wait_limit(
    tmp_path, monkeypatch, operation
):
    clock = FakeClock()
    core = build_container(tmp_path, clock=clock)
    dispatcher = core.dispatcher
    first = _submit(core, "w03-expired")
    second = _submit(core, "w03-next")
    claim = core.jobs.claim("cpu", "cpu:0")
    assert claim is not None and claim.job_id == first
    plan = core.jobs.build_plan(claim)
    cancelled = operation == "finish_cancelled"
    if cancelled:
        core.jobs.request_cancel(core.settings.principal("operator"), first)
    clock.advance(claim.timeout_seconds + 1)

    entered, proceed, lost = (threading.Event() for _ in range(3))
    transition = getattr(core.jobs, operation)

    def observe(*args):
        entered.set()
        assert proceed.wait(10)
        try:
            return transition(*args)
        except sqlite3.OperationalError as exc:
            assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            lost.set()
            raise

    monkeypatch.setattr(core.jobs, operation, observe)
    running = asyncio.create_task(dispatcher._execute(claim, plan))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            proceed.set()
            assert await asyncio.to_thread(lost.wait, 8), "SQLite never exhausted its wait"
            assert "cpu:0" not in core.jobs.free_slots("cpu")
            writer.rollback()
        await asyncio.wait_for(running, 8)
        final = core.jobs.public(first)
        assert final["state"] == ("CANCELLED" if cancelled else "FAILED")
        if not cancelled:
            assert final["error"]["code"] == "TIMEOUT"
        assert final["artifact_ids"] == []
        assert "cpu:0" in core.jobs.free_slots("cpu")
        await dispatcher.tick()
        await dispatcher.drain()
        assert core.jobs.public(second)["state"] == "SUCCEEDED"
    finally:
        proceed.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await dispatcher.close()
        core.close()


async def test_w04_cleanup_does_not_change_symlink_or_hardlink_targets(tmp_path):
    app = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        core = app.state.container
        staging = core.objects.new_staging("w04-links")
        external = tmp_path / "outside"
        external.mkdir()
        external.chmod(0o755)
        symlinked = external / "symlinked"
        hardlinked = external / "hardlinked"
        for path in (symlinked, hardlinked):
            path.write_bytes(path.name.encode())
            path.chmod(0o644)
        (staging / "symlink").symlink_to(symlinked)
        (staging / "directory").symlink_to(external, target_is_directory=True)
        nested = staging / "nested"
        nested.mkdir()
        os.link(hardlinked, nested / "hardlink")
        nested.chmod(0)
        staging.chmod(0o500)
        core.objects.cleanup_staging("w04-links")
        assert not staging.exists()
        assert stat.S_IMODE(external.stat().st_mode) == 0o755
        for path in (symlinked, hardlinked):
            assert path.read_bytes() == path.name.encode()
            assert stat.S_IMODE(path.stat().st_mode) == 0o644


async def test_w05_communicate_reaps_descendant_holding_stdout_and_stderr(tmp_path):
    app = _build_app(tmp_path)
    async with app.router.lifespan_context(app):
        store = app.state.container.objects
        staging = store.new_staging("w05-inherited-pipes")
        marker = tmp_path / "descendant.pid"
        child = """
import os, sys, time
from pathlib import Path
pid = os.fork()
if pid:
    Path(sys.argv[1]).write_text(str(pid))
    os.write(1, b'stdout')
    os.write(2, b'stderr')
    os._exit(0)
time.sleep(30)
"""
        process = await spawn_worker(
            staging, [sys.executable, "-I", "-c", child, str(marker)],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        result = await asyncio.wait_for(process.communicate(), 5)
        assert result == (b"stdout", b"stderr")
        assert process.returncode == 0
        await _assert_pid_gone(int(marker.read_text()), process.pid)
        assert store.reserved_bytes == 0


async def test_w06_each_import_reclaims_its_own_temporary_file(tmp_path, monkeypatch):
    config = base_config(limits={"store_bytes": 4 * len(PNG_79) + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    core = app.state.container
    entered, resume = threading.Event(), threading.Event()
    import_file = core.assets.import_asset_file
    first_paths = []

    def hold_first(principal, project, filename, path, key):
        if filename == "first.png":
            first_paths.append(path)
            entered.set()
            assert resume.wait(10)
        return import_file(principal, project, filename, path, key)

    monkeypatch.setattr(core.assets, "import_asset_file", hold_first)

    async def upload(api, name):
        return await api.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": f"{name}.png"},
            headers={**OPERATOR, "Content-Type": "application/octet-stream",
                     "Idempotency-Key": f"w06-import-{name}"},
            content=PNG_79,
        )

    async with app.router.lifespan_context(app), _client(app) as api:
        first = asyncio.create_task(upload(api, "first"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert (await upload(api, "second")).status_code == 201
            assert list(core.objects.incoming_dir.iterdir()) == first_paths
            assert (await upload(api, "third")).status_code == 201
            assert list(core.objects.incoming_dir.iterdir()) == first_paths
        finally:
            resume.set()
            assert (await first).status_code == 201
        assert not list(core.objects.incoming_dir.iterdir())


@pytest.mark.parametrize("shutdown", [False, True])
async def test_w07_writer_wait_allows_get_and_tracks_submit_through_handoff(
    tmp_path, monkeypatch, shutdown
):
    app = _build_app(tmp_path)
    core = app.state.container
    successor = Container(core.settings)
    entered = threading.Event()
    submit = core.jobs.submit
    body = {"project_id": "demo", "model": MODEL, "parameters": {"prompt": "writer wait"}}
    headers = {**OPERATOR, "Idempotency-Key": "w07-writer-wait"}

    def observe(*args):
        entered.set()
        return submit(*args)

    monkeypatch.setattr(core.jobs, "submit", observe)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    closing = request = None
    try:
        async with _client(app) as api:
            with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                request = asyncio.create_task(api.post("/v1/jobs", headers=headers, json=body))
                assert await asyncio.to_thread(entered.wait, 2)
                listing = await asyncio.wait_for(
                    api.get("/v1/jobs", headers=OPERATOR, params={"project_id": "demo"}), 1
                )
                assert listing.status_code == 200
                assert not request.done()
                if shutdown:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                    closing = asyncio.create_task(lifespan.__aexit__(None, None, None))
                    await asyncio.sleep(0.1)
                    assert not closing.done()
                    with pytest.raises(StoreLocked):
                        successor.acquire_store()
                writer.rollback()
            if not shutdown:
                response = await asyncio.wait_for(request, 5)
                replay = await api.post("/v1/jobs", headers=headers, json=body)
                assert response.status_code == replay.status_code == 202
                assert response.json()["id"] == replay.json()["id"]
    finally:
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        if closing is None:
            await lifespan.__aexit__(None, None, None)
        else:
            await asyncio.wait_for(closing, 5)

    if shutdown:
        restarted = _build_app(tmp_path)
        async with restarted.router.lifespan_context(restarted), _client(restarted) as api:
            before = await api.get("/v1/jobs", headers=OPERATOR, params={"project_id": "demo"})
            replay = await api.post("/v1/jobs", headers=headers, json=body)
            assert before.status_code == 200 and replay.status_code == 202
            assert [job["id"] for job in before.json()["items"]] == [replay.json()["id"]]


if __name__ == "__main__":
    asyncio.run(_crash_fixture(Path(sys.argv[1])))
