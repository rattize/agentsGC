"""Re-audit 210ad7f cross-cutting regressions V01–V07.

Each test turns one corrected observation from
``audit/recheck-210ad7f/FINDINGS.md`` into an explicit assertion.  The tests
drive the real application (``create_app`` with its ASGI lifespan), the real
``RuntimeService``, the real adapters, the real ``ObjectStore``, real native
child processes and the real SQLite database.  Only the external world is
faked: a dedicated systemd unit, NVML, the upstream Stable Audio HTTP service
and, for V05, a loopback uvicorn listener.  Standard runs stay offline,
model-free and never touch CUDA, systemd, a model weight or an external network
service.

The map to the findings is recorded in ``tests/integration/RECHECK5_REGRESSIONS.md``.
The audit diagnostic ``audit/recheck-210ad7f/reproduce.py`` asserts the *old*
defects; its exit status is not acceptance.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import ArtifactCandidate, Progress, Result, RuntimeFault
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storeio import IMPORT_IO
from studio.core.storelock import StoreLocked
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from studio.storage import objects as objects_module
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    FAST_GRACE,
    GPU_UNIT,
    audio_stack,
)
from tests.integration.support import (
    GPU_IMAGE_MODELS,
    OPERATOR,
    base_config,
    db_path,
    import_asset,
    objects_files,
    submit_ok,
    wait_terminal,
    write_config,
)

MODEL = {"id": "mock-image", "version": "1"}
PNG_79 = fixtures.png_checkerboard()
FRAME_WRITER = """
import json, os, struct, sys, time
descriptor = int(os.environ["CREATION_WORKER_OUTPUT_FD"])
frames = json.loads(sys.argv[1])
for path, payload_hex in frames:
    payload = bytes.fromhex(payload_hex)
    header = json.dumps({"path": path, "size": len(payload)}).encode()
    frame = struct.pack(">I", len(header)) + header + payload
    view = memoryview(frame)
    while view:
        view = view[os.write(descriptor, view):]
time.sleep(float(sys.argv[2]))
"""
DIRECT_WRITE = """
import sys
from pathlib import Path
root = Path(sys.argv[1])
for name in ("one", "two"):
    try:
        (root / name).write_bytes(b"x" * 48)
    except OSError as exc:
        print(exc.errno, flush=True)
    else:
        print("wrote", flush=True)
"""
DESCENDANT_EXITS = """
import os, sys, time
from pathlib import Path
staging, release, finished, pidfile = map(Path, sys.argv[1:])
pid = os.fork()
if pid:
    pidfile.write_text(str(pid))
    os._exit(0)
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    staging.mkdir(exist_ok=True)
    (staging / "after").write_bytes(b"x" * 48)
except OSError:
    pass
finished.touch()
os._exit(0)
"""
DESCENDANT_LIVES = """
import os, sys, time
from pathlib import Path
staging, release, finished, pidfile = map(Path, sys.argv[1:])
pid = os.fork()
if pid:
    pidfile.write_text(str(pid))
    time.sleep(60)
    os._exit(0)
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
try:
    staging.mkdir(exist_ok=True)
    (staging / "after").write_bytes(b"x" * 48)
except OSError:
    pass
finished.touch()
os._exit(0)
"""


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------
def _build_app(tmp_path: Path, *, config: dict | None = None):
    config_path = write_config(tmp_path / "studio.yaml", config or base_config())
    return create_app(
        data_dir=tmp_path / "data", config_path=config_path, profile="mock"
    )


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        trust_env=False,
    )


async def _submit_async(api: httpx.AsyncClient, key: str, **overrides) -> str:
    body = {
        "project_id": "demo",
        "model": dict(MODEL),
        "parameters": {"prompt": key},
    }
    body.update(overrides)
    response = await api.post(
        "/v1/jobs", headers={**OPERATOR, "Idempotency-Key": key}, json=body
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def _wait_terminal_async(
    api: httpx.AsyncClient, job_id: str, *, timeout: float = 20.0
) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        response = await api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
            return last
        await asyncio.sleep(0.01)
    raise AssertionError(f"job {job_id} did not reach a terminal state; last={last}")


def _snapshot(data_dir: Path) -> dict[str, object]:
    with sqlite3.connect(db_path(data_dir)) as connection:
        jobs = connection.execute(
            "SELECT id, state, revision, fence FROM jobs ORDER BY id"
        ).fetchall()
        assets = connection.execute(
            "SELECT id, storage_key FROM assets ORDER BY id"
        ).fetchall()
        slots = connection.execute(
            "SELECT slot_id, job_id, fence FROM slots ORDER BY slot_id"
        ).fetchall()
    root = data_dir / "objects"
    objects = (
        sorted(
            (str(path.relative_to(root)), path.stat().st_size)
            for path in root.rglob("*")
            if path.is_file()
        )
        if root.exists()
        else []
    )
    staging_root = data_dir / "staging"
    staging = (
        sorted(path.name for path in staging_root.iterdir())
        if staging_root.exists()
        else []
    )
    quarantine_root = data_dir / "quarantine"
    quarantine = (
        sorted(path.name for path in quarantine_root.iterdir())
        if quarantine_root.exists()
        else []
    )
    return {
        "jobs": jobs,
        "assets": assets,
        "slots": slots,
        "objects": objects,
        "staging": staging,
        "quarantine": quarantine,
    }


def _physical_bytes(store) -> int:
    """Independent physical bytes below every store directory (not SQLite)."""
    total = 0
    for base in (
        store.objects_dir,
        store.staging_dir,
        getattr(store, "native_dir", None),
        store.quarantine_dir,
    ):
        if base is None or not base.exists():
            continue
        for directory, _dirnames, files in os.walk(base):
            for name in files:
                try:
                    total += os.lstat(os.path.join(directory, name)).st_size
                except OSError:
                    continue
    return total


@contextmanager
def _capacity_sampler(store):
    """Poll the ledger and an independent physical walk in one sampler."""
    peak = {"ledger": 0, "disk": 0}
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            peak["ledger"] = max(peak["ledger"], store.capacity_used())
            peak["disk"] = max(peak["disk"], _physical_bytes(store))
            time.sleep(0.001)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield peak
    finally:
        stop.set()
        thread.join(timeout=10)


def _temp_files(store) -> list[Path]:
    prefix = objects_module.TEMP_PREFIX
    return [path for path in store.root.rglob(f"{prefix}*") if path.is_file()]


def _candidate(name: str = "child.png") -> ArtifactCandidate:
    return ArtifactCandidate(
        relative_path=name,
        role="source",
        format="png",
        media_type="image/png",
        preview_kind=None,
        parent_paths=(),
        metadata={},
    )


def _frames(*items: tuple[str, bytes]) -> str:
    return json.dumps([[path, payload.hex()] for path, payload in items])


async def _assert_pid_gone(pid: int, pgid: int | None = None) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError(f"descendant {pid} is still alive")
    if pgid is None:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"process group {pgid} is still alive")


@contextmanager
def _loopback_app(tmp_path: Path, config: dict):
    """A real uvicorn API on loopback for the V05 GET during a writer hold."""
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "the loopback API did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", app.state.container
    finally:
        server.should_exit = True
        thread.join(timeout=20)


# ---------------------------------------------------------------------------
# V01 — a cancelled import is tracked through shutdown and the hand-off
# ---------------------------------------------------------------------------
async def test_cancelled_import_is_held_until_shutdown_releases_the_store(
    tmp_path: Path,
) -> None:
    app = _build_app(tmp_path)
    old = app.state.container
    old.dispatcher.tick_seconds = 5.0
    next_owner = Container(old.settings)
    entered = threading.Event()
    proceed = threading.Event()
    done = threading.Event()
    actual_path = old.objects.object_path
    actual_import = old.assets.import_asset_file
    observed: dict[str, object] = {}

    def blocked_path(key: str):
        path = actual_path(key)
        entered.set()
        assert proceed.wait(20)
        return path

    def observed_import(*args):
        try:
            return actual_import(*args)
        except Exception as exc:  # noqa: BLE001 - surfaced by the test
            observed["error"] = type(exc).__name__
            raise
        finally:
            done.set()

    old.objects.object_path = blocked_path
    old.assets.import_asset_file = observed_import
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting: asyncio.Task[None] | None = None
    try:
        async with _client(app) as api:
            request = asyncio.create_task(
                api.post(
                    "/v1/assets",
                    params={"project_id": "demo", "filename": "fixture.png"},
                    headers={
                        **OPERATOR,
                        "Content-Type": "application/octet-stream",
                        "Idempotency-Key": "v01-cancelled-upload",
                    },
                    content=PNG_79,
                )
            )
            assert await asyncio.to_thread(entered.wait, 20), (
                "the import never reached the object-directory barrier"
            )
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request
            # The cancelled request's worker thread is still tracked.
            assert sum(
                count for key, count in old.store_io._inflight.items()
                if key.startswith(f"{IMPORT_IO}:")
            ) == 1
            assert old.ownership.owned is True

            # Shutdown starts while the import thread is held.  It must keep
            # the data root: a second Container cannot acquire it yet.
            exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.sleep(0.2)
            assert not exiting.done(), "shutdown released the store while the import ran"
            with pytest.raises(StoreLocked):
                next_owner.acquire_store()
            assert old._store_lock is not None

            before = _snapshot(old.settings.data_dir)
            proceed.set()
            assert await asyncio.to_thread(done.wait, 20)
            await asyncio.wait_for(exiting, timeout=20)
            exiting = None

        assert "error" not in observed, observed
        # The import ended before the hand-off; the next owner acquires only
        # now and sees no change after it owns the root.
        after_shutdown = _snapshot(old.settings.data_dir)
        assert after_shutdown["staging"] == []
        assert after_shutdown["assets"], after_shutdown
        next_owner.acquire_store()
        try:
            assert next_owner.ownership.owned is True
            after_handoff = _snapshot(old.settings.data_dir)
            assert after_handoff == after_shutdown
            await asyncio.sleep(0.2)
            assert _snapshot(old.settings.data_dir) == after_handoff
        finally:
            next_owner.release_store()
        assert old.ownership.owned is False
        # While the import was held only its upload temp existed; the final
        # object directory was created before the hand-off, not after it.
        assert before["assets"] == [], before
        assert before["objects"] and all(
            path.startswith("incoming/") for path, _size in before["objects"]
        ), before
        assert after_shutdown["objects"], after_shutdown
    finally:
        proceed.set()
        if exiting is not None:
            await asyncio.gather(exiting, return_exceptions=True)
        if old._store_lock is not None:
            await lifespan.__aexit__(None, None, None)


# ---------------------------------------------------------------------------
# V02 — aggregate native output, exact fit, direct writes and parallel writers
# ---------------------------------------------------------------------------
def test_native_two_frames_never_exceed_the_cap_on_disk_or_ledger(
    tmp_path: Path,
) -> None:
    """V02 audit shape: cap 64 B, two 48 B frames, never 96 B on disk."""
    observed: dict[str, object] = {}
    config = base_config(limits={"store_bytes": 65, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    adapter = container.adapters["mock"]

    async def run(plan, _emit):
        process = await spawn_worker(
            plan.staging,
            [
                sys.executable,
                "-I",
                "-c",
                FRAME_WRITER,
                _frames(("one.bin", b"x" * 48), ("two.bin", b"x" * 48)),
                "0.3",
            ],
        )
        try:
            await process.wait()
        except RuntimeFault as fault:
            observed["code"] = fault.code
            observed["returncode"] = process.returncode
            observed["left"] = (
                sorted(path.name for path in plan.staging.iterdir())
                if plan.staging.exists()
                else []
            )
            raise
        return Result([_candidate()], None, 7, {})

    adapter.run = run
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "v02-two-frames")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "DISK_FULL", final
    assert final["artifact_ids"] == []
    assert observed["code"] == "DISK_FULL"
    assert observed["returncode"] != 0
    assert observed["left"] == []
    assert peak["ledger"] <= 64, peak
    assert peak["disk"] <= 64, peak
    assert container.objects.usage() == 0
    assert container.objects.reserved_bytes == 0
    assert list(container.objects.staging_dir.iterdir()) == []
    assert _temp_files(container.objects) == []
    assert objects_files(container.settings.data_dir) == []
    with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_native_79_byte_artifact_and_placement_fit_158(tmp_path: Path) -> None:
    """V02 exact fit: a valid 79 B artifact plus its 79 B placement."""
    assert len(PNG_79) == 79
    config = base_config(limits={"store_bytes": 159, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    adapter = container.adapters["mock"]

    async def run(plan, _emit):
        process = await spawn_worker(
            plan.staging,
            [
                sys.executable,
                "-I",
                "-c",
                FRAME_WRITER,
                _frames(("child.png", PNG_79)),
                "0.05",
            ],
        )
        assert await process.wait() == 0
        return Result([_candidate()], None, 7, {})

    adapter.run = run
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "v02-exact-fit")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "SUCCEEDED", final
    assert final["artifact_ids"]
    assert peak["ledger"] <= 158, peak
    assert peak["disk"] <= 158, peak
    assert container.objects.usage() == 79
    assert container.objects.reserved_bytes == 0
    assert container.objects.capacity_used() == 79
    assert list(container.objects.staging_dir.iterdir()) == []
    assert _temp_files(container.objects) == []


def test_native_output_upload_and_placement_share_one_budget(tmp_path: Path) -> None:
    """V02 parallel writers: native output, an upload, an input and placement."""
    budget = 600
    config = base_config(limits={"store_bytes": budget + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    adapter = container.adapters["mock"]
    entered = threading.Event()
    release = threading.Event()

    async def run(plan, _emit):
        process = await spawn_worker(
            plan.staging,
            [
                sys.executable,
                "-I",
                "-c",
                FRAME_WRITER,
                _frames(("child.png", PNG_79)),
                "0.05",
            ],
        )
        assert await process.wait() == 0
        return Result([_candidate()], None, 7, {})

    async def held_after_execute(_claim, _result) -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 20)

    adapter.run = run
    container.dispatcher._after_execute = held_after_execute
    try:
        with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
            imported = import_asset(
                api,
                OPERATOR,
                "v02-input",
                PNG_79,
                filename="input.png",
            )
            assert imported.status_code == 201, imported.text
            accepted = submit_ok(
                api,
                OPERATOR,
                "v02-parallel",
                input_asset_ids=[imported.json()["id"]],
            )
            deadline = time.monotonic() + 20
            while not entered.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert entered.is_set(), "the native job never reached post-processing"
            # The native output and the private input are on disk; a second
            # upload must still fit the same ledger.
            other = import_asset(
                api,
                OPERATOR,
                "v02-upload",
                PNG_79,
                filename="other.png",
            )
            assert other.status_code == 201, other.text
            release.set()
            final = wait_terminal(api, OPERATOR, accepted["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert peak["ledger"] <= budget, peak
        assert peak["disk"] <= budget, peak
        assert container.objects.reserved_bytes == 0
        assert container.objects.capacity_used() <= budget
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []
    finally:
        release.set()


def test_native_child_direct_write_is_denied_before_writing(tmp_path: Path) -> None:
    """V02: a child cannot create files in the read-only staging tree."""
    app = _build_app(tmp_path)
    container = app.state.container
    store = container.objects

    async def scenario() -> None:
        staging = store.new_staging("v02-direct-denied")
        process = await spawn_worker(
            staging,
            [sys.executable, "-I", "-c", DIRECT_WRITE, str(staging)],
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await process.communicate()
        assert process.returncode == 0
        assert out.decode().split() == ["13", "13"], out
        assert not (staging / "one").exists()
        assert not (staging / "two").exists()
        assert store.usage() == 0
        assert store.reserved_bytes == 0
        assert _physical_bytes(store) == 0

    with TestClient(app):
        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# V03 — the whole process group is reaped before staging or the ledger moves
# ---------------------------------------------------------------------------
async def test_wait_reaps_descendant_before_releasing_the_fence(
    tmp_path: Path,
) -> None:
    """V03: a leader exits 0; wait() does not return until its child is gone."""
    app = _build_app(tmp_path)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"
    async with app.router.lifespan_context(app):
        store = app.state.container.objects
        staging = store.new_staging("v03-descendant")
        unrelated = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", "import time; time.sleep(60)"
        )
        try:
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_EXITS,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            assert await process.wait() == 0
            descendant = int(pidfile.read_text())
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            store.cleanup_staging("v03-descendant")
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()
            assert unrelated.returncode is None, "an unrelated process was signalled"
        finally:
            if unrelated.returncode is None:
                unrelated.kill()
            await unrelated.wait()


async def test_cleanup_reaps_descendant_before_releasing_the_fence(
    tmp_path: Path,
) -> None:
    """V03 cancel/shutdown: Core cleanup stops the group before the tree moves."""
    app = _build_app(tmp_path)
    release = tmp_path / "release"
    finished = tmp_path / "finished"
    pidfile = tmp_path / "pid"
    async with app.router.lifespan_context(app):
        store = app.state.container.objects
        staging = store.new_staging("v03-descendant-cleanup")
        unrelated = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", "import time; time.sleep(60)"
        )
        try:
            process = await spawn_worker(
                staging,
                [
                    sys.executable,
                    "-I",
                    "-c",
                    DESCENDANT_LIVES,
                    str(staging),
                    str(release),
                    str(finished),
                    str(pidfile),
                ],
            )
            deadline = time.monotonic() + 5
            while not pidfile.exists():
                assert time.monotonic() < deadline, "the descendant never started"
                await asyncio.sleep(0.01)
            store.cleanup_staging("v03-descendant-cleanup")
            descendant = int(pidfile.read_text())
            await _assert_pid_gone(descendant, process.pid)
            assert store.reserved_bytes == 0
            assert store.usage() == 0
            assert not staging.exists()
            release.touch()
            await asyncio.sleep(0.2)
            assert not finished.exists()
            assert not staging.exists()
            assert unrelated.returncode is None, "an unrelated process was signalled"
            with contextlib.suppress(RuntimeFault, TimeoutError):
                await process.wait()
        finally:
            if unrelated.returncode is None:
                unrelated.kill()
            await unrelated.wait()


# ---------------------------------------------------------------------------
# V04 — a transient SQLITE_BUSY keeps the GPU slot until a durable release
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _gpu_app(tmp_path: Path):
    config = base_config(
        models=GPU_IMAGE_MODELS,
        runtime={"idle_seconds": 0, **FAST_GRACE},
    )
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    unit = FakeUnitController(GPU_UNIT, active=True)
    runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        observer=FakeGpuObserver(total_mib=24576, free_mib=24000, temperature_c=50),
        units={GPU_UNIT: unit},
        auto_monitor=False,
    )
    container.runtime = runtime
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            yield app, container, api, unit


async def test_gpu_recovery_retries_after_sqlite_busy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    async with _gpu_app(tmp_path) as (_app, container, api, _unit):
        dispatch = container.dispatcher
        stuck = await _submit_async(api, "v04-stuck")
        pending = await _submit_async(api, "v04-next")
        claim = container.jobs.claim("gpu", "gpu:0")
        assert claim is not None and claim.job_id == stuck
        assert container.jobs.fail(
            stuck,
            claim.fence,
            "CLEANUP_UNVERIFIED",
            "Fixture cleanup",
            release_slot=False,
        )
        dispatch._quarantined_jobs.add(stuck)
        dispatch._gpu_quarantined = True
        assert (await container.runtime.status())["state"] == "IDLE"

        with sqlite3.connect(db_path(container.settings.data_dir)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(dispatch._gpu_tick(), timeout=7)
            elapsed = asyncio.get_running_loop().time() - started
            # The first release was refused with SQLITE_BUSY; the slot and the
            # quarantine flag are still held, so the next job stays queued.
            assert elapsed >= 4.5, elapsed
            assert dispatch._gpu_quarantined is True
            assert dispatch._quarantined_jobs == {stuck}
            assert container.jobs.free_slots("gpu") == []
            assert container.jobs.public(pending)["state"] == "QUEUED"
            writer.rollback()

        for _ in range(3):
            await dispatch._gpu_tick()
            await dispatch.drain()

        assert dispatch._gpu_quarantined is False
        assert dispatch._quarantined_jobs == set()
        assert "gpu:0" in container.jobs.free_slots("gpu")
        final = await _wait_terminal_async(api, pending)
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        await dispatch.close()


# ---------------------------------------------------------------------------
# V05 — the timeout write waits off-loop; a loopback GET keeps making progress
# ---------------------------------------------------------------------------
def test_timeout_write_keeps_a_loopback_get_responsive(tmp_path: Path) -> None:
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    timeout_entered = threading.Event()
    with _loopback_app(tmp_path, config) as (base_url, container):
        real_begin = container.jobs.begin_timeout

        def observed_begin(job_id: str, fence: str) -> bool:
            timeout_entered.set()
            return real_begin(job_id, fence)

        container.jobs.begin_timeout = observed_begin
        submitted = httpx.post(
            f"{base_url}/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "v05-timeout"},
            json={
                "project_id": "demo",
                "model": dict(MODEL),
                "parameters": {"prompt": "v05 stall", "simulate": "stall"},
            },
            timeout=10,
        )
        assert submitted.status_code == 202, submitted.text
        job_id = submitted.json()["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = httpx.get(
                f"{base_url}/v1/jobs/{job_id}", headers=OPERATOR, timeout=10
            ).json()
            if job["state"] == "RUNNING":
                break
            time.sleep(0.01)
        assert job["state"] == "RUNNING", job

        # Start the writer just before the 1 s claim deadline, so the real
        # timeout path's BEGIN IMMEDIATE is the one that has to wait.
        time.sleep(0.55)
        locked = threading.Event()
        release_writer = threading.Event()

        def holder() -> None:
            with sqlite3.connect(db_path(container.settings.data_dir)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                locked.set()
                release_writer.wait(10)
                writer.rollback()

        writer_thread = threading.Thread(target=holder, daemon=True)
        writer_thread.start()
        assert locked.wait(5), "the competing writer never took the lock"
        assert timeout_entered.wait(5), "the real timeout path never started"

        started = time.monotonic()
        response = httpx.get(
            f"{base_url}/v1/jobs/{job_id}", headers=OPERATOR, timeout=5
        )
        elapsed = time.monotonic() - started
        assert response.status_code == 200, response.text
        assert elapsed < 0.15, f"the loopback GET took {elapsed:.3f}s while SQLite waited"

        release_writer.set()
        writer_thread.join(timeout=10)
        final = wait_terminal(
            _SyncClient(base_url), OPERATOR, job_id, timeout=20
        )
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "TIMEOUT", final
        assert final["artifact_ids"] == []
        assert objects_files(container.settings.data_dir) == []
        with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0

        # A cancel persisted before the deadline wins over the timeout.
        cancelled = httpx.post(
            f"{base_url}/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "v05-cancel"},
            json={
                "project_id": "demo",
                "model": dict(MODEL),
                "parameters": {"prompt": "v05 cancel", "simulate": "stall"},
            },
            timeout=10,
        )
        assert cancelled.status_code == 202, cancelled.text
        cancel_id = cancelled.json()["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = httpx.get(
                f"{base_url}/v1/jobs/{cancel_id}", headers=OPERATOR, timeout=10
            ).json()
            if job["state"] == "RUNNING":
                break
            time.sleep(0.01)
        assert job["state"] == "RUNNING", job
        answer = httpx.post(
            f"{base_url}/v1/jobs/{cancel_id}/cancel", headers=OPERATOR, timeout=10
        )
        assert answer.status_code == 200, answer.text
        final = wait_terminal(_SyncClient(base_url), OPERATOR, cancel_id, timeout=20)
        assert final["state"] == "CANCELLED", final
        assert final["artifact_ids"] == []


class _SyncClient:
    """Minimal ``wait_terminal`` adapter over a loopback base URL."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def get(self, path: str, *, headers):
        return httpx.get(f"{self.base_url}{path}", headers=headers, timeout=10)


# ---------------------------------------------------------------------------
# V06 — a successful load qualifies only its own probe snapshot
# ---------------------------------------------------------------------------
def test_successful_load_does_not_qualify_a_concurrent_degraded_probe(
    tmp_path: Path,
) -> None:
    with audio_stack(tmp_path) as stack:
        api = stack.api
        adapter = stack.adapter
        upstream = stack.upstream
        loading = threading.Event()
        release_load = threading.Event()
        failing = {"catalogue": False}
        transport = adapter.client._transport
        respond = transport.handler

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/models/load":
                # The load's own readiness probe has already observed 3 s.
                # Only now make the concurrent diagnostic degrade.
                failing["catalogue"] = True
                upstream.max_duration = 20
                loading.set()
                await asyncio.to_thread(release_load.wait, 20)
            if failing["catalogue"] and request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
            return respond(request)

        transport.handler = handler
        try:
            submitted = api.post(
                "/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "v06-concurrent-probe"},
                json={
                    "project_id": "demo",
                    "model": {"id": AUDIO_MODEL, "version": "1"},
                    "parameters": {"prompt": "v06", "duration": 1},
                },
            )
            assert submitted.status_code == 202, submitted.text
            job_id = submitted.json()["id"]
            deadline = time.monotonic() + 10
            while not loading.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert loading.is_set(), "the load POST was never held"

            # The diagnostic completes while the load POST is held: it sees
            # health 20 s and a 503 catalogue, so it is degraded and may not
            # publish.  The load has not published its own 3 s yet either.
            diagnostic = api.get("/v1/backends", headers=OPERATOR)
            assert diagnostic.status_code == 200, diagnostic.text
            assert adapter.last_health is not None
            assert adapter.last_health["max_duration"] == 20
            assert adapter.last_health["status"] == "degraded"
            assert adapter.last_health["qualified"] is False
            before_release = api.get(
                f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR
            )
            assert before_release.status_code == 200, before_release.text
            duration = before_release.json()["input_schema"]["properties"]["duration"]
            assert duration["maximum"] == 30.0
            starts_before = stack.unit.start_calls

            release_load.set()
            final = wait_terminal(api, OPERATOR, job_id, timeout=20)
            assert final["state"] == "SUCCEEDED", final
            assert final["artifact_ids"]
            assert adapter.qualified is True
            assert adapter.last_health["max_duration"] == 20
            assert adapter.last_health["qualified"] is False
            advertised = adapter.describe()[0]["input_schema"]["properties"]["duration"]
            assert (advertised["maximum"], advertised["default"]) == (3.0, 3.0)

            before = len(upstream.requests)
            rest = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
            assert rest.status_code == 200, rest.text
            duration = rest.json()["input_schema"]["properties"]["duration"]
            assert (duration["maximum"], duration["default"]) == (3.0, 3.0)
            assert len(upstream.requests) == before, "reading the model probed upstream"
            assert stack.unit.start_calls == starts_before
        finally:
            release_load.set()


# ---------------------------------------------------------------------------
# V07 — the 1 Hz decision samples the clock after the writer wait
# ---------------------------------------------------------------------------
async def test_progress_after_writer_wait_is_one_write(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    container = app.state.container
    clock = {"value": 1000.0}
    container.clock.monotonic = lambda: clock["value"]  # type: ignore[method-assign]
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            job_id = await _submit_async(api, "v07-progress")
            claim = container.jobs.claim("cpu", "cpu:0")
            assert claim is not None and claim.job_id == job_id
            record = container.jobs.record_progress
            # Genuine transitions are immediate in one fixed tick.
            assert record(job_id, claim.fence, Progress("LOADING", "load", None))
            assert container.jobs.public(job_id)["state"] == "LOADING"
            assert record(job_id, claim.fence, Progress("RUNNING", "run", 5.0))
            assert container.jobs.public(job_id)["state"] == "RUNNING"
            clock["value"] += 2.0
            before = container.jobs.public(job_id)["revision"]

            sampled = threading.Event()
            real_monotonic = container.clock.monotonic

            def sampled_time() -> float:
                sampled.set()
                return real_monotonic()

            with sqlite3.connect(db_path(container.settings.data_dir)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                container.clock.monotonic = sampled_time  # type: ignore[method-assign]
                first = asyncio.create_task(
                    asyncio.to_thread(
                        record,
                        job_id,
                        claim.fence,
                        Progress("RUNNING", "one", 20.0),
                    )
                )
                await asyncio.sleep(0.1)
                assert not sampled.is_set(), (
                    "the clock was sampled before the SQLite writer wait"
                )
                clock["value"] += 2.0
                writer.rollback()
                assert await first is True
                assert sampled.is_set()
                assert (
                    record(
                        job_id,
                        claim.fence,
                        Progress("RUNNING", "two", 40.0),
                    )
                    is False
                )
            assert container.jobs.public(job_id)["revision"] == before + 1

            # A terminal transition leaves no marker behind.
            assert container.jobs.fail(
                job_id, claim.fence, "INTERNAL", "fixture cleanup"
            )
            assert [key for key in container.jobs._progress_marks if key[0] == job_id] == []
            assert container.jobs.public(job_id)["state"] == "FAILED"
