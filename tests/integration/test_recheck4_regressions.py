"""Re-audit 2bac20c cross-cutting regressions U01–U06.

Each test turns one corrected observation from
``audit/recheck-2bac20c/FINDINGS.md`` into an explicit assertion.  The tests
drive the real application (``create_app`` with its ASGI lifespan), the real
``RuntimeService``, the real adapters, the real ``ObjectStore`` and the real
SQLite database.  Only the external world is faked: a dedicated systemd unit,
NVML and, for U03/U04, a loopback HTTP fixture and the real stdio MCP
subprocess.  Standard runs stay offline, model-free and never touch CUDA,
systemd, a model weight or an external network service.

The map to the findings is recorded in
``tests/integration/RECHECK4_REGRESSIONS.md``.  The audit diagnostic
``audit/recheck-2bac20c/reproduce.py`` asserts the *old* defects; its exit
status is not acceptance.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.backends.paths import spawn_worker
from studio.contracts.runtime import ArtifactCandidate, Progress, Result, RuntimeFault
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController
from studio.storage import objects as objects_module
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    AUDIO_TOKEN,
    AUDIO_UNIT,
    AudioUpstream,
    _audio_config,
)
from tests.integration.support import (
    OPERATOR,
    base_config,
    db_path,
    objects_files,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)

MODEL = {"id": "mock-image", "version": "1"}
PNG_101 = b"\x89PNG\r\n\x1a\n" + b"\x00" * 93
WRITE_BYTES = (
    "import sys; from pathlib import Path; "
    "Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))"
)
#: Native workers stream artifacts through the Core-owned output fd (V02);
#: direct writes into plan.staging are denied by the read-only fence.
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


def _frames(*items: tuple[str, bytes]) -> str:
    return json.dumps([[path, payload.hex()] for path, payload in items])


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
    """Logical rows plus every durable file in the store."""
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


@contextmanager
def _capacity_sampler(store):
    """Poll ``usage() + reserved_bytes`` under the ledger lock."""
    peak = {"value": 0}
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            peak["value"] = max(peak["value"], store.capacity_used())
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


def _staging_entries(store) -> list[str]:
    if not store.staging_dir.exists():
        return []
    return sorted(path.name for path in store.staging_dir.iterdir())


def _marks(container, job_id: str) -> list[tuple[str, str]]:
    return [key for key in container.jobs._progress_marks if key[0] == job_id]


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


def _freeze_monotonic(container, value: float = 1000.0) -> dict[str, float]:
    clock = {"value": value}
    container.clock.monotonic = lambda: clock["value"]  # type: ignore[method-assign]
    return clock


# ---------------------------------------------------------------------------
# U01 — the final SQL COMMIT and collection I/O stay inside the ownership
# ---------------------------------------------------------------------------
async def test_final_commit_guard_keeps_the_store_until_the_writer_ends(
    tmp_path: Path,
) -> None:
    """Hold the real final SQL ``COMMIT``: the next owner gets ``StoreLocked``."""
    app = _build_app(tmp_path)
    container = app.state.container
    container.dispatcher.tick_seconds = 5.0
    committing = threading.Event()
    release_commit = threading.Event()
    published = threading.Event()
    writer = threading.local()
    connect = container.db._connect
    real_publish = container.assets.publish_success

    class CommitGate:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def execute(self, sql, *args):
            if sql == "COMMIT" and getattr(writer, "publishing", False):
                committing.set()
                assert release_commit.wait(20)
            return self.connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def gated_connect():
        connection = connect()
        return (
            CommitGate(connection)
            if getattr(writer, "publishing", False)
            else connection
        )

    def publish_and_signal(**kwargs):
        writer.publishing = True
        try:
            return real_publish(**kwargs)
        finally:
            writer.publishing = False
            published.set()

    container.db._connect = gated_connect
    container.assets.publish_success = publish_and_signal
    stack = AsyncExitStack()
    closing: asyncio.Task[None] | None = None
    try:
        await stack.enter_async_context(app.router.lifespan_context(app))
        api = await stack.enter_async_context(_client(app))
        job_id = await _submit_async(api, "u01-final-commit")
        container.dispatcher.wake()
        assert await asyncio.to_thread(committing.wait, 20), (
            "the real final COMMIT was never reached"
        )

        # The transaction is not durable yet; the job is still
        # POST_PROCESSING and the placed files are unregistered.
        before = _snapshot(container.settings.data_dir)
        assert before["jobs"][0][1] == "POST_PROCESSING", before["jobs"]
        assert before["assets"] == []
        assert before["objects"]

        closing = asyncio.create_task(stack.aclose())
        await asyncio.sleep(0.3)
        assert not closing.done(), "shutdown released the store while COMMIT ran"
        assert container._store_lock is not None
        assert container.ownership.owned is True
        contender = Container(container.settings)
        with pytest.raises(StoreLocked):
            contender.acquire_store()

        release_commit.set()
        await asyncio.wait_for(closing, timeout=20)
        assert await asyncio.to_thread(published.wait, 20)
        assert container._store_lock is None
        assert container.ownership.owned is False

        committed = _snapshot(container.settings.data_dir)
        assert committed["jobs"][0][1] == "SUCCEEDED", committed["jobs"]
        assert len(committed["assets"]) == 2

        # The writer finished before the hand-off; the next owner sees exactly
        # the committed state and no write arrives after it acquired the root.
        second = Container(container.settings)
        second.acquire_store()
        try:
            assert second.ownership.owned is True
            assert _snapshot(container.settings.data_dir) == committed
        finally:
            second.release_store()
    finally:
        release_commit.set()
        if closing is not None:
            if not closing.done():
                await asyncio.gather(closing, return_exceptions=True)
        else:
            await stack.aclose()


async def test_collection_past_a_short_shutdown_grace_keeps_the_store(
    tmp_path: Path,
) -> None:
    """A 0.1 s grace is not a licence to delete a collection still copying."""
    app = _build_app(tmp_path)
    container = app.state.container
    container.dispatcher.cancel_grace_seconds = 0.1
    entered = threading.Event()
    allow = threading.Event()
    cleaned = threading.Event()
    real_collect = container.objects.collect
    real_cleanup = container.objects.cleanup_staging

    def held_collect(*args, **kwargs):
        entered.set()
        assert allow.wait(20)
        return real_collect(*args, **kwargs)

    def observed_cleanup(fence: str) -> None:
        real_cleanup(fence)
        cleaned.set()

    container.objects.collect = held_collect
    container.objects.cleanup_staging = observed_cleanup
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting: asyncio.Task | None = None
    try:
        async with _client(app) as api:
            await _submit_async(api, "u01-collection-grace")
            assert await asyncio.to_thread(entered.wait, 20), (
                "the collection copy was never reached"
            )

        exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
        # The first wait is bounded by the 0.1 s cancel grace; the shutdown must
        # then keep waiting for the real copy instead of releasing the root.
        await asyncio.sleep(0.35)
        assert not exiting.done(), "shutdown released the store before the copy ended"
        assert not cleaned.is_set(), "staging was removed while collection copied"
        assert container._store_lock is not None
        assert container.ownership.owned is True
        contender = Container(container.settings)
        with pytest.raises(StoreLocked):
            contender.acquire_store()

        allow.set()
        await exiting
        exiting = None
    finally:
        allow.set()
        if exiting is not None:
            await exiting
        if container._store_lock is not None:
            await lifespan.__aexit__(None, None, None)

    assert cleaned.is_set(), "the staging tree was never cleaned after the copy"
    data_dir = container.settings.data_dir
    after_close = _snapshot(data_dir)
    assert after_close["assets"] == []
    assert after_close["staging"] == []
    # The interrupted collection had already placed its copies; they are not
    # referenced and are the next owner's to reclaim without touching old files.
    assert after_close["objects"]

    second = Container(container.settings)
    second.start()
    try:
        document = second.jobs.public(after_close["jobs"][0][0])
        assert document["state"] == "INTERRUPTED"
        assert document["error"]["code"] == "RESTARTED"
        recovered = _snapshot(data_dir)
        assert recovered["staging"] == []
        assert recovered["objects"] == []
        assert recovered["quarantine"]
    finally:
        second.close()


# ---------------------------------------------------------------------------
# U02 — the supported native boundary and the documented raw bypass
# ---------------------------------------------------------------------------
def test_native_worker_over_budget_fails_disk_full_with_zero_fragments(
    tmp_path: Path,
) -> None:
    """V02: cap 64 B, two 48 B frames never put 96 B on disk."""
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
        accepted = submit_ok(api, OPERATOR, "u02-native-over-budget")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "DISK_FULL", final
    assert final["artifact_ids"] == []
    assert observed["code"] == "DISK_FULL"
    assert observed["returncode"] != 0
    assert observed["left"] == []
    assert peak["value"] <= 64, peak
    assert container.objects.usage() == 0
    assert container.objects.reserved_bytes == 0
    assert _staging_entries(container.objects) == []
    assert _temp_files(container.objects) == []
    assert objects_files(container.settings.data_dir) == []
    with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_raw_subprocess_bypass_is_charged_and_rejected_at_collection(
    tmp_path: Path,
) -> None:
    """The audit bypass is a documented residual: charged, rejected at collect.

    ``asyncio.create_subprocess_exec`` is not the supported boundary, so the
    child is *not* stopped mid-write.  Its 101 B land in staging, ``usage()``
    sees them, and the collection quota rejects the job with ``DISK_FULL`` and
    zero published assets/fragments.
    """
    observed: dict[str, object] = {}
    config = base_config(limits={"store_bytes": 65, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    adapter = container.adapters["mock"]

    async def run(plan, _emit):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            WRITE_BYTES,
            str(plan.staging / "child.png"),
            PNG_101.hex(),
        )
        observed["returncode"] = await asyncio.wait_for(process.wait(), timeout=5)
        observed["usage"] = container.objects.usage()
        observed["reserved"] = container.objects.reserved_bytes
        return Result([_candidate()], None, 7, {})

    adapter.run = run
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "u02-raw-bypass")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert observed["returncode"] == 0, "the raw child was stopped mid-write"
    assert observed["usage"] == 101, observed
    assert observed["reserved"] == 0, observed
    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "DISK_FULL", final
    assert final["artifact_ids"] == []
    assert peak["value"] > 64, "the raw bytes were not charged"
    assert container.objects.usage() == 0
    assert container.objects.reserved_bytes == 0
    assert _staging_entries(container.objects) == []
    assert _temp_files(container.objects) == []
    assert objects_files(container.settings.data_dir) == []
    with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_native_worker_exact_fit_settles_and_publishes(tmp_path: Path) -> None:
    """A valid 79 B child output plus its 79 B placement fits exactly in 158 B."""
    png = fixtures.png_checkerboard()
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
                _frames(("child.png", png)),
                "0.05",
            ],
        )
        assert await process.wait() == 0
        return Result([_candidate()], None, 7, {})

    adapter.run = run
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "u02-native-exact-fit")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "SUCCEEDED", final
    assert final["artifact_ids"]
    assert peak["value"] <= 158, peak
    assert container.objects.usage() == len(png)
    assert container.objects.reserved_bytes == 0
    assert container.objects.capacity_used() == len(png)
    assert _staging_entries(container.objects) == []
    assert _temp_files(container.objects) == []


async def test_stable_audio_exact_fit_settles_inside_the_budget(tmp_path: Path) -> None:
    """A normal Stable Audio WAV plus its placement copy fits exactly."""
    wav = fixtures.wav_tone()
    budget = 2 * len(wav)
    async with _audio_app(
        tmp_path,
        readiness_seconds=1.0,
        limits={"store_bytes": budget + 1, "reserve_bytes": 1},
    ) as (_app, container, _unit, upstream, adapter, api):
        adapter._client = httpx.AsyncClient(
            base_url="http://127.0.0.1:9",
            transport=httpx.MockTransport(upstream),
            trust_env=False,
        )
        with _capacity_sampler(container.objects) as peak:
            job_id = await _submit_audio(api, "u02-stable-audio-exact-fit")
            final = await _wait_terminal_async(api, job_id)

    assert final["state"] == "SUCCEEDED", final
    assert final["artifact_ids"]
    assert peak["value"] <= budget, peak
    assert container.objects.usage() == len(wav)
    assert container.objects.reserved_bytes == 0
    assert container.objects.capacity_used() == len(wav)
    assert _staging_entries(container.objects) == []
    assert _temp_files(container.objects) == []


# ---------------------------------------------------------------------------
# U03 — a real loopback HTTP exchange is bounded by the whole window
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _audio_app(
    tmp_path: Path, *, readiness_seconds: float, limits: dict | None = None
):
    """Real app + Runtime + Stable Audio adapter, without a TestClient."""
    config = _audio_config(
        tmp_path,
        token=AUDIO_TOKEN,
        binding=None,
        idle_seconds=0,
        readiness_seconds=readiness_seconds,
    )
    if limits:
        config["limits"].update(dict(limits))
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=write_config(tmp_path / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    unit = FakeUnitController(AUDIO_UNIT, active=True)
    runtime = RuntimeService(
        container.settings.runtime,
        container.adapters,
        units={AUDIO_UNIT: unit},
        auto_monitor=False,
    )
    container.runtime = runtime
    adapter = container.adapters[AUDIO_MODEL]
    upstream = AudioUpstream()
    # The ASGI startup probe uses a fast local transport; each test then swaps
    # in the real loopback client after the lifespan is running.
    adapter._client = httpx.AsyncClient(
        base_url="http://127.0.0.1:9",
        transport=httpx.MockTransport(upstream),
        trust_env=False,
    )
    try:
        async with app.router.lifespan_context(app):
            await adapter.aclose()
            # The startup probe above is fixture setup, not part of the
            # measurement; each test counts only requests after this point.
            upstream.requests.clear()
            async with _client(app) as api:
                yield app, container, unit, upstream, adapter, api
    finally:
        await adapter.aclose()


@asynccontextmanager
async def _loopback_upstream(
    upstream: AudioUpstream,
    *,
    slow_path: str | None = None,
    chunk: int = 8,
    chunk_delay: float = 0.035,
    delay_path: str | None = None,
    body_delay: float = 0.0,
):
    """A real loopback HTTP server delegating to the Stable Audio fixture."""
    paths: list[str] = []
    errors: list[str] = []
    tasks: set[asyncio.Task] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            tasks.add(task)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("iso-8859-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or 0)
            body = await reader.readexactly(length) if length else b""
            path = target.split("?", 1)[0]
            paths.append(path)
            request = httpx.Request(
                method,
                f"http://127.0.0.1:{port}{target}",
                headers=headers,
                content=body,
            )
            response = upstream(request)
            payload = response.content
            writer.write(
                b"HTTP/1.1 "
                + str(response.status_code).encode("ascii")
                + b" "
                + response.reason_phrase.encode("iso-8859-1")
                + b"\r\n"
            )
            for name, value in response.headers.items():
                if name.lower() in ("content-length", "connection", "transfer-encoding"):
                    continue
                writer.write(f"{name}: {value}\r\n".encode("iso-8859-1"))
            writer.write(
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode(
                    "ascii"
                )
            )
            await writer.drain()
            if path == slow_path:
                for offset in range(0, len(payload), chunk):
                    await asyncio.sleep(chunk_delay)
                    writer.write(payload[offset : offset + chunk])
                    await writer.drain()
            else:
                if path == delay_path and body_delay:
                    await asyncio.sleep(body_delay)
                writer.write(payload)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            writer.close()
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await writer.wait_closed()
            if task is not None:
                tasks.discard(task)

    server = await asyncio.start_server(handle, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, paths, errors
    finally:
        server.close()
        await server.wait_closed()
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await task


def _closed_loopback_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


async def _submit_audio(api: httpx.AsyncClient, key: str, *, duration: float = 1):
    response = await api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "recheck4 loopback", "duration": duration},
        },
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


async def test_real_loopback_slow_body_ends_readiness_near_the_window(
    tmp_path: Path,
) -> None:
    async with _audio_app(tmp_path, readiness_seconds=0.12) as (
        _app,
        _container,
        _unit,
        upstream,
        adapter,
        api,
    ):
        async with _loopback_upstream(upstream, slow_path="/health") as (
            port,
            paths,
            errors,
        ):
            adapter._client = httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            )
            elapsed: dict[str, float] = {}
            real_load = adapter.load

            async def timed_load(plan):
                started = asyncio.get_running_loop().time()
                try:
                    return await real_load(plan)
                finally:
                    elapsed["value"] = asyncio.get_running_loop().time() - started

            adapter.load = timed_load
            job_id = await _submit_audio(api, "u03-slow-body")
            final = await _wait_terminal_async(api, job_id)

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "MODEL_UNAVAILABLE", final
    # The audited base took ~0.29 s (the whole trickled body); the fix ends the
    # exchange at the 120 ms window.
    assert 0.10 <= elapsed["value"] < 0.25, elapsed
    assert paths == ["/health"], paths
    assert errors == [], errors
    assert "/models" not in upstream.paths
    assert "/models/load" not in upstream.paths
    assert "/audio/generate" not in upstream.paths


async def test_real_loopback_persistent_refusal_sends_one_health(
    tmp_path: Path,
) -> None:
    async with _audio_app(tmp_path, readiness_seconds=0.035) as (
        _app,
        container,
        _unit,
        upstream,
        adapter,
        api,
    ):
        port = _closed_loopback_port()
        attempts: list[str] = []

        class RecordingRefusal(httpx.AsyncBaseTransport):
            def __init__(self) -> None:
                self.inner = httpx.AsyncHTTPTransport()

            async def handle_async_request(self, request: httpx.Request):
                attempts.append(request.url.path)
                return await self.inner.handle_async_request(request)

            async def aclose(self) -> None:
                await self.inner.aclose()

        adapter._client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            transport=RecordingRefusal(),
            trust_env=False,
        )
        load_times: list[float] = []
        real_load = adapter.load

        async def timed_load(plan):
            clock = asyncio.get_running_loop().time
            started = clock()
            try:
                return await real_load(plan)
            finally:
                load_times.append(clock() - started)

        async def delay_before_load(_claim):
            # Exercise a pre-load delay longer than the readiness assertion.
            await asyncio.sleep(0.32)

        adapter.load = timed_load
        container.dispatcher._after_claim = delay_before_load
        job_id = await _submit_audio(api, "u03-refusal")
        final = await _wait_terminal_async(api, job_id)

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "MODEL_UNAVAILABLE", final
    # On the audited base the 35 ms sleep reached the deadline and a second
    # /health was sent at ~35.6 ms.
    assert attempts == ["/health"], attempts
    assert len(load_times) == 1 and 0.03 <= load_times[0] < 0.3, load_times
    assert upstream.paths == []


async def test_real_loopback_success_inside_the_window_loads_and_generates_once(
    tmp_path: Path,
) -> None:
    async with _audio_app(tmp_path, readiness_seconds=0.12) as (
        _app,
        _container,
        unit,
        upstream,
        adapter,
        api,
    ):
        async with _loopback_upstream(
            upstream, delay_path="/health", body_delay=0.06
        ) as (port, paths, errors):
            adapter._client = httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False
            )
            job_id = await _submit_audio(api, "u03-inside-window")
            final = await _wait_terminal_async(api, job_id)
            content = None
            if final["artifact_ids"]:
                content = await api.get(
                    f"/v1/assets/{final['artifact_ids'][0]}/content",
                    headers=OPERATOR,
                )

    assert final["state"] == "SUCCEEDED", (final, paths, errors)
    assert final["artifact_ids"]
    assert content is not None
    assert errors == [], errors
    assert paths.count("/health") == 1, paths
    assert paths.count("/models") == 1, paths
    assert paths.count("/models/load") == 1, paths
    assert paths.count("/audio/generate") == 1, paths
    assert paths.index("/models/load") < paths.index("/audio/generate")
    assert content.status_code == 200
    assert content.content[:4] == b"RIFF"
    assert content.content[8:12] == b"WAVE"


# ---------------------------------------------------------------------------
# U05 — marker expiry is serialised with a fresh progress update
# ---------------------------------------------------------------------------
async def test_marker_expiry_is_serialised_with_a_fresh_update(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    container = app.state.container
    clock = _freeze_monotonic(container)
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            first = await _submit_async(api, "u05-first")
            second = await _submit_async(api, "u05-second")
            a = container.jobs.claim("cpu", "cpu:0")
            b = container.jobs.claim("cpu", "cpu:1")
            assert a is not None and a.job_id == first
            assert b is not None and b.job_id == second
            emit = container.jobs.record_progress
            assert emit(first, a.fence, Progress("RUNNING", "start", 1.0))
            clock["value"] += 2.0
            before = container.jobs.public(first)["revision"]

            selected = threading.Event()
            proceed = threading.Event()
            main_thread = threading.get_ident()
            key = (first, a.fence)

            class PauseBeforePop(dict):
                def pop(self, item, default=None):
                    if item == key and threading.get_ident() != main_thread:
                        selected.set()
                        assert proceed.wait(5)
                    return super().pop(item, default)

            container.jobs._progress_marks = PauseBeforePop(
                container.jobs._progress_marks
            )
            with ThreadPoolExecutor(2) as workers:
                other = workers.submit(
                    emit,
                    second,
                    b.fence,
                    Progress("RUNNING", "other-job", 1.0),
                )
                assert selected.wait(5), "the stale marker was never selected"
                fresh = workers.submit(
                    emit,
                    first,
                    a.fence,
                    Progress("RUNNING", "normal-1", 10.0),
                )
                # The fixed ordering (transaction + marker lock) makes the fresh
                # update wait for the expiry instead of writing a marker that the
                # paused expiry then deletes.
                await asyncio.sleep(0.2)
                assert not fresh.done(), "a fresh marker was written during expiry"
                proceed.set()
                assert other.result(5)
                assert fresh.result(5) is True

            assert (
                emit(first, a.fence, Progress("RUNNING", "normal-2", 20.0)) is False
            )
            assert container.jobs.public(first)["revision"] == before + 1

            # Terminal and requeue paths leave no marker behind.
            assert container.jobs.fail(first, a.fence, "INTERNAL", "fixture cleanup")
            assert _marks(container, first) == []
            assert container.jobs.fail(second, b.fence, "INTERNAL", "fixture cleanup")
            assert _marks(container, second) == []

            # Genuine state transitions remain immediate inside one fixed tick.
            third = await _submit_async(api, "u05-third")
            c = container.jobs.claim("cpu", "cpu:0")
            assert c is not None and c.job_id == third
            assert emit(third, c.fence, Progress("PREPARING", "prepare", 1.0))
            assert _marks(container, third)
            assert container.jobs.requeue(third, c.fence, "gpu_offline")
            assert _marks(container, third) == []

            fourth = await _submit_async(api, "u05-fourth")
            d = container.jobs.claim("cpu", "cpu:0")
            assert d is not None
            # The requeued third job is older and is re-claimed first; its new
            # fence starts a fresh progress history.  The fourth job stays
            # queued behind it.
            assert d.job_id == third
            assert emit(third, d.fence, Progress("LOADING", "loading", None))
            assert container.jobs.public(third)["state"] == "LOADING"
            assert emit(third, d.fence, Progress("RUNNING", "running", 5.0))
            assert container.jobs.public(third)["state"] == "RUNNING"
            assert container.jobs.fail(third, d.fence, "INTERNAL", "fixture cleanup")
            assert _marks(container, third) == []
            # The queued fourth job has no marker either.
            assert _marks(container, fourth) == []
            assert container.jobs._progress_marks == {}


# ---------------------------------------------------------------------------
# U06 — SQLite writer waits stay off the event loop; publication still expires
# ---------------------------------------------------------------------------
async def test_tick_and_loop_stay_responsive_during_sqlite_writer_contention(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    barrier = threading.Event()
    allow = threading.Event()

    async def before_commit(_job_id: str, _fence: str) -> None:
        barrier.set()
        await asyncio.to_thread(allow.wait, 20)

    container.dispatcher._before_commit = before_commit
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            job_id = await _submit_async(api, "u06-writer-contention")
            first_tick = asyncio.create_task(container.dispatcher.tick())
            await asyncio.wait_for(first_tick, timeout=5)
            assert await asyncio.to_thread(barrier.wait, 10), (
                "the job never reached the publication barrier"
            )

            for _ in range(3):
                locked = threading.Event()
                release_writer = threading.Event()

                def hold_writer() -> None:
                    with sqlite3.connect(db_path(container.settings.data_dir)) as writer:
                        writer.execute("BEGIN IMMEDIATE")
                        locked.set()
                        release_writer.wait(5)
                        writer.rollback()

                holder = threading.Thread(target=hold_writer, daemon=True)
                holder.start()
                assert locked.wait(5), "the competing writer never took the lock"

                loop = asyncio.get_running_loop()
                callback = loop.create_future()
                started = loop.time()
                loop.call_later(
                    0.02, lambda: callback.set_result(loop.time() - started)
                )
                tick = asyncio.create_task(container.dispatcher.tick())
                await asyncio.sleep(0.02)
                observed = await asyncio.wait_for(callback, timeout=1.0)
                assert observed < 0.15, (
                    f"the 20 ms loop callback ran after {observed:.3f}s"
                )
                assert not tick.done(), "the tick did not wait for the SQLite writer"

                # Keep the writer for the audit's ~400 ms window.
                await asyncio.sleep(0.4)
                assert not tick.done(), "the tick completed while the writer was held"
                release_writer.set()
                await asyncio.to_thread(holder.join, 5)
                await asyncio.wait_for(tick, timeout=5)

            # Three 0.4 s holds already consume more than the 1 s claim
            # deadline; releasing the publication now must still settle TIMEOUT.
            allow.set()
            await asyncio.wait_for(container.dispatcher.drain(), timeout=10)
            final = await _wait_terminal_async(api, job_id)

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "TIMEOUT", final
    assert final["artifact_ids"] == []
    assert objects_files(container.settings.data_dir) == []
    with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
