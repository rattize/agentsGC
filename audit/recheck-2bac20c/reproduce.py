"""Defect diagnostics on 2bac20c, using only disposable local fixtures."""

from __future__ import annotations

import asyncio
import contextlib
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.contracts.runtime import ArtifactCandidate, Progress, Result, RuntimeFault
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container
from tests.core.test_progress import _claim, _submit
from tests.integration.recheck_support import audio_stack
from tests.integration.test_recheck3_regressions import _audio_job, _duration_bounds
from tests.backends.test_stable_audio_http import Upstream, make_adapter, stable_plan
from tests.integration.recheck_support import build_png, png_rows
from tests.integration.support import (
    OPERATOR,
    base_config,
    query_one,
    submit_ok,
    wait_terminal,
    write_config,
)


def app_at(root: Path, **options):
    return create_app(
        data_dir=root / "data",
        config_path=write_config(root / "studio.yaml", base_config(**options)),
        profile="mock",
    )


def second_core(root: Path):
    return create_app(
        data_dir=root / "data", config_path=root / "studio.yaml", profile="mock"
    ).state.container


@contextlib.asynccontextmanager
async def asgi_client(app):
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            trust_env=False,
        ) as client,
    ):
        yield client


async def submit_image(client, key: str) -> str:
    response = await client.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "Audit fixture"},
        },
    )
    assert response.status_code == 202
    return response.json()["id"]


async def commit_after_final_check(root: Path) -> None:
    app = app_at(root)
    old = app.state.container
    old.dispatcher.tick_seconds = 5.0
    committing = threading.Event()
    proceed = threading.Event()
    done = threading.Event()
    writer = threading.local()
    connect = old.db._connect
    publish = old.assets.publish_success
    result = {}

    class CommitGate:
        def __init__(self, connection: sqlite3.Connection):
            self.connection = connection

        def execute(self, sql, *args):
            if sql == "COMMIT":
                committing.set()
                assert proceed.wait(6)
            return self.connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def gated_connect():
        connection = connect()
        return CommitGate(connection) if getattr(writer, "publishing", False) else connection

    def publish_and_signal(**kwargs):
        writer.publishing = True
        try:
            result["count"] = len(publish(**kwargs))
        except Exception as exc:
            result["error"] = type(exc).__name__
        finally:
            writer.publishing = False
            done.set()

    old.db._connect = gated_connect
    old.assets.publish_success = publish_and_signal
    try:
        async with asgi_client(app) as api:
            job_id = await submit_image(api, "audit-commit-after-ownership-check")
            old.dispatcher.wake()
            assert await asyncio.to_thread(committing.wait, 4)
        new = second_core(root)
        new.acquire_store()
        try:
            assert not old.ownership.owned and new.ownership.owned and not done.is_set()
            before = query_one(root / "data", "SELECT state FROM jobs WHERE id=?", (job_id,))
            proceed.set()
            assert await asyncio.to_thread(done.wait, 3)
            after = query_one(root / "data", "SELECT state FROM jobs WHERE id=?", (job_id,))
            assert (before, after, result.get("count")) == ("POST_PROCESSING", "SUCCEEDED", 2)
            print(f"commit after final ownership check: second owner held flock; {before}->{after}; {result}")
        finally:
            new.release_store()
    finally:
        proceed.set()


async def staging_removed_after_shutdown_grace(root: Path) -> None:
    app = app_at(root)
    old = app.state.container
    old.dispatcher.cancel_grace_seconds = 0.1
    collecting = threading.Event()
    proceed = threading.Event()
    cleaned = threading.Event()
    result = {}
    collect = old.objects.collect
    cleanup = old.objects.cleanup_staging

    def hold_collect(candidates, staging, **kwargs):
        result["staging"] = staging
        collecting.set()
        assert proceed.wait(5)
        return collect(candidates, staging, **kwargs)

    def observe_cleanup(fence):
        cleanup(fence)
        if result.get("staging") == old.objects.staging_path(fence):
            cleaned.set()

    old.objects.collect = hold_collect
    old.objects.cleanup_staging = observe_cleanup
    try:
        async with asgi_client(app) as api:
            await submit_image(api, "audit-collection-longer-than-grace")
            assert await asyncio.to_thread(collecting.wait, 4)
        new = second_core(root)
        new.acquire_store()
        try:
            staging = result["staging"]
            files_before = sum(item.is_file() for item in staging.iterdir())
            assert not old.ownership.owned and new.ownership.owned and not cleaned.is_set()
            proceed.set()
            assert await asyncio.to_thread(cleaned.wait, 3)
            assert files_before > 0 and not staging.exists()
            print(f"collection past shutdown grace: second owner held flock; staging files {files_before}->0, directory exists={staging.exists()}")
        finally:
            new.release_store()
    finally:
        proceed.set()


def worker_direct_output(root: Path) -> None:
    cap = 64
    app = app_at(root, limits={"store_bytes": cap + 1, "reserve_bytes": 1})
    core = app.state.container
    image = build_png(10, 10, color_type=2, raw=png_rows([bytes(range(30)) for _ in range(10)]))
    peak = {}

    async def run(plan, _emit):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c",
            "import sys; from pathlib import Path; Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2]))",
            str(plan.staging / "child.png"), image.hex(),
        )
        assert await asyncio.wait_for(process.wait(), timeout=4) == 0
        peak.update(bytes=core.objects.usage(), reserved=core.objects.reserved_bytes)
        return Result(
            [ArtifactCandidate("child.png", "source", "png", "image/png", None, (), {})],
            None, 7, {},
        )

    core.adapters["mock"].run = run
    with TestClient(app) as api:
        job = submit_ok(api, OPERATOR, "audit-direct-worker-filesystem")
        finished = wait_terminal(api, OPERATOR, job["id"])
        assert peak["bytes"] + peak["reserved"] > cap
        assert finished["state"] == "FAILED" and finished["error"]["code"] == "DISK_FULL"
        assert not finished["artifact_ids"]
        print(
            f"native fixture child output: cap={cap}, usage={peak['bytes']}, reserved={peak['reserved']};"
            f" {finished['state']}/{finished['error']['code']}, assets={len(finished['artifact_ids'])}"
        )


async def slow_http_chunks(root: Path) -> None:
    paths = []
    connected = []
    body = b'{"status":"ok","cuda_available":true,"service_max_duration":3}'

    async def handler(reader, writer):
        connected.append(asyncio.current_task())
        try:
            start = await reader.readuntil(b"\r\n\r\n")
            paths.append(start.split(b" ")[1].decode())
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode()
                + b"\r\nConnection: close\r\nContent-Type: application/json\r\n\r\n"
            )
            for offset in range(0, len(body), 8):
                await asyncio.sleep(0.035)
                writer.write(body[offset : offset + 8])
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async with await asyncio.start_server(handler, host="127.0.0.1", port=0) as server:
        port = server.sockets[0].getsockname()[1]
        adapter = make_adapter(root, Upstream(), readiness_seconds=0.12)
        await adapter.client.aclose()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            adapter._client = client
            loop = asyncio.get_running_loop()
            started = loop.time()
            code = "SUCCEEDED"
            try:
                await asyncio.wait_for(adapter.load(stable_plan(root)), timeout=2)
            except RuntimeFault as exc:
                code = exc.code
            elapsed = loop.time() - started
            assert elapsed > 0.20 and paths == ["/health"] and code == "MODEL_UNAVAILABLE"
            print(f"loopback HTTP body chunks: window=0.12s, elapsed={elapsed:.3f}s, paths={paths}, result={code}")
        await asyncio.gather(*connected)


async def retry_after_window(root: Path) -> None:
    adapter = make_adapter(root, Upstream(), readiness_seconds=0.035)
    times = []
    now = asyncio.get_running_loop().time
    started = now()

    def refused(request):
        times.append((request.url.path, now() - started))
        raise httpx.ConnectError("fixture refused", request=request)

    adapter.client._transport.handler = refused
    try:
        await adapter.load(stable_plan(root))
    except RuntimeFault as exc:
        assert exc.code == "MODEL_UNAVAILABLE"
    finally:
        await adapter.aclose()
    assert len(times) == 2 and times[1][1] > 0.035
    assert all(path == "/health" for path, _ in times)
    print("readiness 35 ms: health GET times", [round(elapsed, 4) for _, elapsed in times])


def unqualified_probe_alters_verified_bound(root: Path) -> None:
    with audio_stack(root) as stack:
        fail_catalogue = False

        def reply(request):
            if fail_catalogue and request.url.path == "/models":
                return httpx.Response(503)
            return stack.upstream(request)

        stack.adapter.client._transport.handler = reply
        assert stack.api.get("/v1/backends", headers=OPERATOR).status_code == 200
        before = _duration_bounds(stack.api)
        first = _audio_job(stack.api, "audit-before-probe", duration=4)
        fail_catalogue = True
        stack.upstream.max_duration = 20
        assert stack.api.get("/v1/backends", headers=OPERATOR).status_code == 200
        after = _duration_bounds(stack.api)
        second = _audio_job(stack.api, "audit-after-probe", duration=4)
        assert (before["maximum"], before["default"]) == (3, 3)
        assert (after["maximum"], after["default"]) == (20, 10)
        assert (first.status_code, second.status_code) == (422, 503)
        assert stack.adapter.qualified is True
        print("failed catalogue: REST max/default 3/3 -> 20/10, 4s status 422 -> 503")


def concurrent_progress_marker_expiry(root: Path) -> None:
    clock = FakeClock()
    core = build_container(root, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock)
    try:
        first = _submit(core, "audit-progress-first")
        second = _submit(core, "audit-progress-second")
        a = _claim(core, first)
        b = _claim(core, second, slot="cpu:1")
        emit = core.jobs.record_progress
        assert emit(first, a.fence, Progress("RUNNING", "start", 1.0))
        clock.advance(2)
        selected, proceed = threading.Event(), threading.Event()
        main_thread = threading.get_ident()
        key = (first, a.fence)

        class PauseBeforePop(dict):
            def pop(self, item, default=None):
                if item == key and threading.get_ident() != main_thread:
                    selected.set()
                    assert proceed.wait(3)
                return super().pop(item, default)

        core.jobs._progress_marks = PauseBeforePop(core.jobs._progress_marks)
        with ThreadPoolExecutor(1) as workers:
            pending = workers.submit(emit, second, b.fence, Progress("RUNNING", "other-job", 1.0))
            try:
                assert selected.wait(3)
                before = core.jobs.public(first)["revision"]
                first_accepted = emit(first, a.fence, Progress("RUNNING", "normal-1", 10.0))
            finally:
                proceed.set()
            assert pending.result(3)
        second_accepted = emit(first, a.fence, Progress("RUNNING", "normal-2", 20.0))
        delta = core.jobs.public(first)["revision"] - before
        assert (first_accepted, second_accepted, delta) == (True, True, 2)
        print("two CPU jobs, fixed tick: same fence accepts two ordinary updates; revision +2")
    finally:
        core.close()


async def dispatcher_tick_blocks_on_sqlite_writer(root: Path) -> None:
    core = build_container(root, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock())
    locked, release = threading.Event(), threading.Event()

    def hold_writer():
        with sqlite3.connect(core.db.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(0.4)
            connection.rollback()

    try:
        with ThreadPoolExecutor(1) as workers:
            holder = workers.submit(hold_writer)
            assert await asyncio.to_thread(locked.wait, 2)
            loop = asyncio.get_running_loop()
            elapsed = loop.create_future()
            start = loop.time()
            loop.call_later(0.02, lambda: elapsed.set_result(loop.time() - start))
            try:
                await core.dispatcher.tick()
                observed = await elapsed
                assert observed > 0.25
                print(f"SQLite writer contention: 20 ms event-loop callback ran after {observed:.3f}s")
            finally:
                release.set()
            holder.result(2)
    finally:
        await core.dispatcher.close()
        core.close()


def main() -> None:
    for check in (commit_after_final_check, staging_removed_after_shutdown_grace, dispatcher_tick_blocks_on_sqlite_writer):
        with TemporaryDirectory(prefix="creation-audit-owner-") as directory:
            asyncio.run(check(Path(directory)))
    with TemporaryDirectory(prefix="creation-audit-worker-") as directory:
        worker_direct_output(Path(directory))
    for check in (slow_http_chunks, retry_after_window):
        with TemporaryDirectory(prefix="creation-audit-audio-") as directory:
            asyncio.run(check(Path(directory)))

    for check in (unqualified_probe_alters_verified_bound, concurrent_progress_marker_expiry):
        with TemporaryDirectory(prefix="creation-audit-observation-") as directory:
            check(Path(directory))


if __name__ == "__main__":
    main()
