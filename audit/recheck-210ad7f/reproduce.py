"""Exercise remaining defects using disposable local SQLite and worker fixtures."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

from studio.api import fixtures
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import Progress, RuntimeFault
from studio.core.container import Container
from tests.backends.test_native_worker_budget import _store
from tests.backends.test_stable_audio_http import Upstream, make_adapter, stable_plan
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container
from tests.core.test_dispatch import _submit
from tests.integration.support import OPERATOR
from tests.integration.test_recheck4_regressions import _build_app, _client


async def upload_after_handoff(root: Path) -> None:
    app = _build_app(root)
    old = app.state.container
    next_owner = Container(old.settings)
    entered, proceed, done = (threading.Event() for _ in range(3))
    actual_path = old.objects.object_path
    actual_import = old.assets.import_asset_file
    observed = {}

    def blocked_path(key):
        path = actual_path(key)
        entered.set()
        assert proceed.wait(10)
        return path

    def observe_import(*args):
        try:
            return actual_import(*args)
        except Exception as exc:
            observed["error"] = type(exc).__name__
            raise
        finally:
            done.set()

    old.objects.object_path = blocked_path
    old.assets.import_asset_file = observe_import
    try:
        async with app.router.lifespan_context(app), _client(app) as api:
            request = asyncio.create_task(
                api.post(
                    "/v1/assets",
                    params={"project_id": "demo", "filename": "fixture.png"},
                    headers={
                        **OPERATOR,
                        "Content-Type": "application/octet-stream",
                        "Idempotency-Key": "audit-cancelled-upload",
                    },
                    content=fixtures.png_checkerboard(),
                )
            )
            assert await asyncio.to_thread(entered.wait, 3)
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request

        next_owner.acquire_store()
        try:
            assert not old.ownership.owned and next_owner.ownership.owned
            before = set(old.objects.objects_dir.iterdir())
            proceed.set()
            assert await asyncio.to_thread(done.wait, 3)
            after = set(old.objects.objects_dir.iterdir())
            assert len(after - before) == 1
            assert observed["error"] == "StoreOwnershipLost"
            print("cancelled upload: old thread created an object directory after hand-off")
        finally:
            next_owner.release_store()
    finally:
        proceed.set()


async def aggregate_worker_limit(root: Path) -> None:
    store = _store(root, 64)
    staging = store.new_staging("audit-worker-files")
    child = """
import sys
import time
from pathlib import Path
root = Path(sys.argv[1])
for name in ("one", "two"):
    (root / name).write_bytes(b"x" * 48)
print(sum(path.stat().st_size for path in root.iterdir()), flush=True)
time.sleep(0.3)
"""
    try:
        async with await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", child, str(staging)],
            stdout=asyncio.subprocess.PIPE,
        ) as process:
            measured = int(await asyncio.wait_for(process.stdout.readline(), 3))
            assert measured == 96
            assert store.capacity_used() <= 64
            print(f"spawn_worker aggregate: cap=64, filesystem={measured}, ledger={store.capacity_used()}")
            await asyncio.wait_for(process.wait(), 3)
    except RuntimeFault as exc:
        assert exc.code == "DISK_FULL"
    else:
        raise AssertionError("the over-quota worker was expected to fail")
    assert store.capacity_used() == 0 and not staging.exists()


async def descendant_outlives_worker(root: Path) -> None:
    store = _store(root / "store", 64)
    staging = store.new_staging("audit-worker-descendant")
    release = root / "release"
    finished = root / "finished"
    child = """
import os
import sys
import time
from pathlib import Path
staging, release, finished = map(Path, sys.argv[1:])
if os.fork():
    os._exit(0)
deadline = time.monotonic() + 3
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if release.exists():
    staging.mkdir(exist_ok=True)
    (staging / "after").write_bytes(b"x" * 48)
    finished.touch()
os._exit(0)
"""
    process = await spawn_worker(
        staging, [sys.executable, "-I", "-c", child, str(staging), str(release), str(finished)]
    )
    assert await asyncio.wait_for(process.wait(), 3) == 0
    assert store.reserved_bytes == 0
    store.cleanup_staging("audit-worker-descendant")
    assert not staging.exists()
    release.touch()
    async with asyncio.timeout(3):
        while not finished.exists():
            await asyncio.sleep(0.01)
    assert (staging / "after").stat().st_size == 48
    print("spawn_worker descendant: 48 B after wait(), reservation release and staging cleanup")


async def busy_gpu_recovery(root: Path) -> None:
    runtime = FakeRuntime()
    core = build_container(root, runtime=runtime, adapter=FakeAdapter(lane="gpu"))
    dispatch = core.dispatcher
    try:
        stuck = _submit(core, "audit-recovery-old")
        pending = _submit(core, "audit-recovery-next")
        claim = core.jobs.claim("gpu", "gpu:0")
        assert claim is not None and claim.job_id == stuck
        core.jobs.fail(
            stuck, claim.fence, "CLEANUP_UNVERIFIED", "Fixture cleanup", release_slot=False
        )
        dispatch._quarantined_jobs.add(stuck)
        dispatch._gpu_quarantined = True
        assert (await runtime.status())["state"] == "IDLE"
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            await asyncio.wait_for(dispatch._gpu_tick(), 7)
            writer.rollback()
        for _ in range(3):
            await dispatch._gpu_tick()
            await dispatch.drain()
        assert not dispatch._gpu_quarantined
        assert dispatch._quarantined_jobs == {stuck}
        assert core.jobs.free_slots("gpu") == []
        assert core.jobs.public(pending)["state"] == "QUEUED"
        print("SQLite busy at GPU recovery: runtime IDLE, slot still occupied after 3 retries")
    finally:
        await dispatch.close()
        core.close()


async def timeout_stalls_loop(root: Path) -> None:
    core = build_container(root)
    dispatch = core.dispatcher
    locked = threading.Event()

    def holder() -> None:
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            locked.set()
            threading.Event().wait(0.4)
            writer.rollback()

    try:
        _submit(core, "audit-timeout-write")
        claim = core.jobs.claim("cpu", "cpu:0")
        assert claim is not None
        writer = asyncio.create_task(asyncio.to_thread(holder))
        assert await asyncio.to_thread(locked.wait, 2)
        loop = asyncio.get_running_loop()
        started = loop.time()
        heartbeat = loop.create_future()
        loop.call_later(0.02, lambda: heartbeat.set_result(loop.time() - started))
        await dispatch._expire(claim, started=False)
        elapsed = await heartbeat
        await writer
        assert elapsed > 0.25
        assert core.jobs.public(claim.job_id)["error"]["code"] == "TIMEOUT"
        print(f"terminal timeout write: 20 ms callback delayed to {elapsed:.3f}s")
    finally:
        await dispatch.close()
        core.close()


async def probe_during_successful_load(root: Path) -> None:
    upstream = Upstream()
    upstream.health_max_duration = 3
    adapter = make_adapter(root, upstream)
    loading, proceed = asyncio.Event(), asyncio.Event()

    async def handler(request):
        if request.url.path == "/models/load":
            loading.set()
            await proceed.wait()
        return upstream(request)

    adapter.client._transport.handler = handler
    task = asyncio.create_task(adapter.load(stable_plan(root)))
    try:
        await asyncio.wait_for(loading.wait(), 3)
        upstream.health_max_duration = 20
        upstream.models_status = 503
        assert await adapter.health() == "degraded"
        assert adapter.last_health["qualified"] is False
        proceed.set()
        await asyncio.wait_for(task, 3)
        snapshot = adapter.last_health
        advertised = adapter.describe()[0]["input_schema"]["properties"]["duration"]["maximum"]
        assert (advertised, snapshot["max_duration"], snapshot["status"], snapshot["qualified"]) == (
            3, 20, "degraded", True
        )
        print("concurrent degraded diagnostic: published bound=3, diagnostic bound=20, qualified=True")
    finally:
        proceed.set()
        await asyncio.gather(task, return_exceptions=True)
        await adapter.aclose()


async def progress_writes_cluster_after_writer_wait(root: Path) -> None:
    clock = FakeClock()
    core = build_container(root, clock=clock)
    original = clock.monotonic
    first_clock_read = threading.Event()

    def sampled_time():
        value = original()
        first_clock_read.set()
        return value

    try:
        job = _submit(core, "audit-progress-busy")
        claim = core.jobs.claim("cpu", "cpu:0")
        assert claim is not None and claim.job_id == job
        record = core.jobs.record_progress
        assert record(job, claim.fence, Progress("RUNNING", "start", 5.0))
        clock.advance(2)
        before = core.jobs.public(job)["revision"]
        clock.monotonic = sampled_time
        with contextlib.closing(sqlite3.connect(core.db.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            first = asyncio.create_task(
                asyncio.to_thread(record, job, claim.fence, Progress("RUNNING", "one", 20.0))
            )
            assert await asyncio.to_thread(first_clock_read.wait, 3)
            clock.advance(2)
            writer.rollback()
            loop = asyncio.get_running_loop()
            start = loop.time()
            assert await first
            assert record(job, claim.fence, Progress("RUNNING", "two", 40.0))
            elapsed = loop.time() - start
        assert core.jobs.public(job)["revision"] == before + 2
        assert elapsed < 0.15
        print(f"progress after writer wait: 2 ordinary writes after release in {elapsed:.3f}s")
    finally:
        await core.dispatcher.close()
        core.close()


def main() -> None:
    checks = (
        upload_after_handoff,
        aggregate_worker_limit,
        descendant_outlives_worker,
        busy_gpu_recovery,
        timeout_stalls_loop,
        probe_during_successful_load,
        progress_writes_cluster_after_writer_wait,
    )
    for check in checks:
        with TemporaryDirectory(prefix="creation-audit-210ad7f-") as directory:
            asyncio.run(check(Path(directory)))


if __name__ == "__main__":
    main()
