"""Reproduce audit findings with disposable stores and supervised local fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import RuntimeFault
from studio.core.container import Container
from studio.storage import objects as objects_module
from tests.backends.test_native_worker_budget import _store
from tests.core.fakes import FakeClock, build_container
from tests.core.test_dispatch import _submit
from tests.integration.support import OPERATOR, base_config
from tests.integration.test_recheck5_regressions import _build_app, _client, _submit_async


async def independent_imports(root: Path) -> None:
    data = fixtures.png_checkerboard()
    config = base_config(limits={"store_bytes": 4 * len(data) + 1, "reserve_bytes": 1})
    app = _build_app(root, config=config)
    core = app.state.container
    entered, resume = threading.Event(), threading.Event()
    import_file = core.assets.import_asset_file

    def hold_first(principal, project, filename, path, key):
        if filename == "first.png":
            entered.set()
            assert resume.wait(8)
        return import_file(principal, project, filename, path, key)

    core.assets.import_asset_file = hold_first

    async def upload(api, name):
        return await api.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": f"{name}.png"},
            headers={
                **OPERATOR,
                "Content-Type": "application/octet-stream",
                "Idempotency-Key": f"audit-import-{name}",
            },
            content=data,
        )

    async with app.router.lifespan_context(app), _client(app) as api:
        first = asyncio.create_task(upload(api, "first"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            second = await upload(api, "second")
            assert second.status_code == 201
            pending = sum(path.is_file() for path in core.objects.incoming_dir.iterdir())
            assert pending == 2
            third = await upload(api, "third")
            assert third.status_code == 503 and third.json()["code"] == "DISK_FULL"
            print("parallel imports: completed HTTP 201 retains temp, next import gets DISK_FULL")
        finally:
            resume.set()
            await first
    assert not list(core.objects.incoming_dir.iterdir())


async def worker_inherited_stdio(root: Path) -> None:
    store = _store(root, 128)
    staging = store.new_staging("audit-stdio-descendant")
    child = """
import os
import time
if os.fork():
    os._exit(0)
time.sleep(8)
os._exit(0)
"""
    process = await spawn_worker(
        staging, [sys.executable, "-I", "-c", child], stdout=asyncio.subprocess.PIPE
    )
    waiter = asyncio.create_task(process.communicate())
    try:
        async with asyncio.timeout(3):
            while process.returncode is None:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.15)
        assert process.returncode == 0 and not waiter.done()
        assert store.reserved_bytes > 0
        print("inherited stdout: leader exit=0; communicate() did not start group cleanup")
    finally:
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        store.cleanup_staging("audit-stdio-descendant")


def liveness(pid: int) -> bool:
    try:
        code = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[-1].split()[0]
    except FileNotFoundError:
        return False
    return code != b"Z"


async def run_crash_fixture(root: Path) -> None:
    app = _build_app(root)
    core = app.state.container

    async def execute(plan, _emit):
        process = await spawn_worker(
            plan.staging,
            [
                sys.executable,
                "-I",
                "-c",
                "import sys,time; from pathlib import Path; marker=Path(sys.argv[1]); "
                "deadline=time.monotonic()+8; "
                "exec('while not marker.exists() and time.monotonic()<deadline: time.sleep(.02)')",
                str(root / "stop"),
            ],
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        print(plan.job_id, process.pid, flush=True)
        await process.wait()
        raise AssertionError("fixture should have stopped")

    core.adapters["mock"].run = execute
    async with app.router.lifespan_context(app), _client(app) as api:
        await _submit_async(api, "audit-native-crash")
        await asyncio.Event().wait()


async def crash_leaves_native_worker(root: Path) -> None:
    fixture = await asyncio.create_subprocess_exec(
        sys.executable, __file__, "--crash-fixture", str(root),
        stdout=asyncio.subprocess.PIPE,
    )
    pid = None
    try:
        line = await asyncio.wait_for(fixture.stdout.readline(), 6)
        job_id, worker = line.decode().split()
        pid = int(worker)
        assert liveness(pid)
        fixture.kill()
        await fixture.wait()
        successor = _build_app(root)
        async with successor.router.lifespan_context(successor), _client(successor) as api:
            response = await api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
            assert response.status_code == 200 and response.json()["state"] == "INTERRUPTED"
            assert liveness(pid)
            print("real Core SIGKILL: next startup recovered INTERRUPTED; native worker still alive")
    finally:
        (root / "stop").touch()
        if fixture.returncode is None:
            fixture.kill()
            await fixture.wait()
        if pid is not None:
            async with asyncio.timeout(9):
                while liveness(pid):
                    await asyncio.sleep(0.02)


async def native_reader_after_handoff(root: Path) -> None:
    app = _build_app(root)
    core = app.state.container
    successor = Container(core.settings)
    fence = "audit-reader-handoff"
    target = core.objects.native_dir / fence / "nested"
    entered, resume, done = (threading.Event() for _ in range(3))
    mkdir = Path.mkdir
    consume = objects_module._NativeProcess._consume_frames

    def hold_mkdir(path, *args, **kwargs):
        if path == target:
            entered.set()
            assert resume.wait(8)
        return mkdir(path, *args, **kwargs)

    def observe_reader(process):
        try:
            return consume(process)
        finally:
            done.set()

    child = """
import json
import os
header = json.dumps({"path": "nested/artifact", "size": 1}).encode()
os.write(int(os.environ["CREATION_WORKER_OUTPUT_FD"]), len(header).to_bytes(4, "big") + header + b"x")
"""
    with (
        patch.object(Path, "mkdir", hold_mkdir),
        patch.object(objects_module._NativeProcess, "_consume_frames", observe_reader),
        patch.object(objects_module, "NATIVE_REAP_TIMEOUT", 0.05),
    ):
        try:
            async with app.router.lifespan_context(app):
                staging = core.objects.new_staging(fence)
                process = await spawn_worker(staging, [sys.executable, "-I", "-c", child])
                assert await asyncio.to_thread(entered.wait, 3)
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except RuntimeFault as exc:
                    assert exc.code == "INTERNAL"
                else:
                    raise AssertionError("expected the reader timeout")
                assert not done.is_set()
                assert core.objects.reserved_bytes == 0
                assert not target.exists()
            successor.acquire_store()
            try:
                assert not core.ownership.owned and successor.ownership.owned
                resume.set()
                assert await asyncio.to_thread(done.wait, 3)
                assert target.is_dir()
                print("native writer timeout: old reader recreated a directory after hand-off")
            finally:
                successor.release_store()
        finally:
            resume.set()


async def submit_stalls_loop(root: Path) -> None:
    app = _build_app(root)
    core = app.state.container
    entered, locked = threading.Event(), threading.Event()
    submit = core.jobs.submit

    def observe_submit(*args, **kwargs):
        entered.set()
        return submit(*args, **kwargs)

    def hold_writer():
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            assert entered.wait(4)
            threading.Event().wait(0.4)
            writer.rollback()

    core.jobs.submit = observe_submit
    async with app.router.lifespan_context(app), _client(app) as api:
        writer = asyncio.create_task(asyncio.to_thread(hold_writer))
        assert await asyncio.to_thread(locked.wait, 2)
        loop = asyncio.get_running_loop()
        start = loop.time()
        callback = loop.create_future()
        loop.call_later(0.04, lambda: callback.set_result(loop.time() - start))
        await _submit_async(api, "audit-submit-busy")
        elapsed = await callback
        await writer
        assert elapsed > 0.25
        print(f"REST submit writer wait: 40 ms callback ran after {elapsed:.3f}s")


def cleanup_changes_other_file(root: Path) -> None:
    store = _store(root / "store", 128)
    fence = "audit-cleanup-symlink"
    staging = store.new_staging(fence)
    outside = root / "unrelated-fixture"
    outside.touch(mode=0o644)
    outside.chmod(0o644)
    (staging / "linked").symlink_to(outside)
    store.cleanup_staging(fence)
    after = stat.S_IMODE(outside.stat().st_mode)
    assert after == 0o600
    print("staging symlink cleanup: unrelated fixture mode changed 0644 -> 0600")


async def sqlite_busy_strands_expired_job(root: Path) -> None:
    clock = FakeClock()
    core = build_container(root, clock=clock)
    try:
        job = _submit(core, "audit-busy-expired")
        claim = core.jobs.claim("cpu", "cpu:0")
        assert claim is not None
        plan = core.jobs.build_plan(claim)
        clock.advance(claim.timeout_seconds + 1)
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                await core.dispatcher._execute(claim, plan)
            except sqlite3.OperationalError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
            else:
                raise AssertionError("expected terminal write to lose the SQLite wait")
            writer.rollback()
        for _ in range(3):
            await core.dispatcher.tick()
            await core.dispatcher.drain()
        assert core.jobs.public(job)["state"] == "PREPARING"
        assert "cpu:0" not in core.jobs.free_slots("cpu")
        print("SQLite busy at deadline and fallback: PREPARING still occupies cpu:0 after 3 ticks")
    finally:
        await core.dispatcher.close()
        core.close()


async def main() -> None:
    for check in (
        independent_imports,
        native_reader_after_handoff,
        submit_stalls_loop,
        worker_inherited_stdio,
        crash_leaves_native_worker,
        sqlite_busy_strands_expired_job,
    ):
        with TemporaryDirectory(prefix="creation-audit-c74dff1-") as directory:
            await check(Path(directory))
    with TemporaryDirectory(prefix="creation-audit-c74dff1-") as directory:
        cleanup_changes_other_file(Path(directory))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--crash-fixture":
        asyncio.run(run_crash_fixture(Path(sys.argv[2])))
    else:
        asyncio.run(main())
