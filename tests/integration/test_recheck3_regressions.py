"""Re-audit 0d9a9ea cross-cutting regressions T01–T06.

Each test turns one corrected observation from
``audit/recheck-0d9a9ea/FINDINGS.md`` into an explicit assertion.  The tests
drive the real application (``create_app`` with its ASGI lifespan), the real
``RuntimeService``, the real adapters, the real ``ObjectStore`` and the real
SQLite database.  Only the external world is faked: a dedicated systemd unit,
NVML and the upstream Stable Audio HTTP service.  Standard runs stay offline,
model-free and never touch CUDA, systemd, a model weight or the network.

The map to the findings is recorded in
``tests/integration/RECHECK3_REGRESSIONS.md``.  The audit diagnostic
``audit/recheck-0d9a9ea/verify.py`` aborts where it asserts the old defect
(``KeyError`` on the audited payload shapes); its exit status is not acceptance.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
import uuid
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.backends.paths import write_artifact
from studio.contracts.runtime import Progress
from studio.core.container import Container
from studio.core.dispatch import Dispatcher
from studio.core.storelock import StoreLocked, StoreOwnershipLost
from studio.runtime.units import FakeUnitController, UnitError
from studio.storage import objects as objects_module
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    GPU_UNIT,
    audio_stack,
    gpu_stack,
)
from tests.integration.support import (
    OPERATOR,
    base_config,
    db_path,
    download,
    get_job,
    import_asset,
    objects_files,
    parse_png,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)

MODEL = {"id": "mock-image", "version": "1"}

#: Mock-image output is 149 B source + 106 B preview = 255 B; the audit budget
#: is 100 B (``store_bytes=101, reserve_bytes=1``).  The exact-fit budget below
#: covers the staging output plus the placement copy peak (2 x 255 = 510).
MOCK_IMAGE_BYTES = 255
AUDIT_BUDGET = 100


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


def _marks(container, job_id: str) -> list[tuple[str, str]]:
    return [key for key in container.jobs._progress_marks if key[0] == job_id]


# ---------------------------------------------------------------------------
# T01 — store ownership survives a held publication, collection and preparation
# ---------------------------------------------------------------------------
async def test_publication_blocked_at_shutdown_cannot_commit_after_handoff(
    tmp_path: Path,
) -> None:
    """The audit barrier: the old success CAS loses to the next real owner."""
    app = _build_app(tmp_path)
    container = app.state.container
    publishing = threading.Event()
    commit = threading.Event()
    completed = threading.Event()
    outcome: dict[str, object] = {}
    real_publish = container.assets.publish_success

    def delayed_publish(**kwargs):
        publishing.set()
        try:
            assert commit.wait(20)
            outcome["assets"] = len(real_publish(**kwargs))
        except BaseException as exc:  # noqa: BLE001 - observed by the test
            outcome["error"] = exc
        finally:
            completed.set()

    container.assets.publish_success = delayed_publish
    stack = AsyncExitStack()
    closing: asyncio.Task[None] | None = None
    try:
        await stack.enter_async_context(app.router.lifespan_context(app))
        api = await stack.enter_async_context(_client(app))
        job_id = await _submit_async(api, "t01-publication-handoff")
        assert await asyncio.to_thread(publishing.wait, 20), (
            "the success CAS was never reached"
        )

        # Shutdown starts while the tracked publication is still blocked.  It
        # must keep the data-root lock: the next owner cannot acquire it.
        closing = asyncio.create_task(stack.aclose())
        await asyncio.sleep(0.3)
        assert not closing.done(), "shutdown released the store while the writer ran"
        assert container._store_lock is not None
        assert container.ownership.owned is True

        before = _snapshot(container.settings.data_dir)
        assert before["jobs"][0][1] == "POST_PROCESSING", before["jobs"]
        assert before["assets"] == []
        assert before["objects"]

        contender = Container(container.settings)
        with pytest.raises(StoreLocked):
            contender.acquire_store()

        # Release the writer: it finishes under the old ownership, then the
        # lifespan closes and only then may the next owner acquire.
        commit.set()
        await asyncio.wait_for(closing, timeout=20)
        assert await asyncio.to_thread(completed.wait, 20)
        assert container._store_lock is None
        assert container.ownership.owned is False
        assert outcome.get("assets") == 2

        second = Container(container.settings)
        second.acquire_store()
        try:
            assert second.ownership.owned is True
            after = _snapshot(container.settings.data_dir)
            assert after["jobs"][0][1] == "SUCCEEDED", after["jobs"]
            assert len(after["assets"]) == 2
        finally:
            second.release_store()
    finally:
        commit.set()
        if closing is not None:
            if not closing.done():
                await asyncio.gather(closing, return_exceptions=True)
        else:
            await stack.aclose()


async def test_shutdown_holds_the_store_while_collection_io_is_in_flight(
    tmp_path: Path,
) -> None:
    """A cancelled collection may not be deleted while it is still copying."""
    app = _build_app(tmp_path)
    container = app.state.container
    entered = threading.Event()
    allow = threading.Event()
    real_collect = container.objects.collect

    def held_collect(*args, **kwargs):
        entered.set()
        assert allow.wait(20)
        return real_collect(*args, **kwargs)

    container.objects.collect = held_collect
    container.dispatcher.cancel_grace_seconds = 10.0
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting: asyncio.Task | None = None
    try:
        async with _client(app) as api:
            job_id = await _submit_async(api, "t01-collection-in-flight")
            assert await asyncio.to_thread(entered.wait, 20), (
                "the artifact collection was never reached"
            )

        exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.sleep(0.2)
        assert not exiting.done(), "shutdown released the store before the I/O ended"
        assert container._store_lock is not None
        assert container.ownership.owned is True
        contender = Container(container.settings)
        with pytest.raises(StoreLocked):
            contender.acquire_store()
        fence = container.jobs.row(job_id)["fence"]
        assert fence is not None
        assert (container.settings.data_dir / "staging" / fence).exists()
        allow.set()
        await exiting
        exiting = None
    finally:
        allow.set()
        if exiting is not None:
            await exiting
        if container._store_lock is not None:
            await lifespan.__aexit__(None, None, None)

    assert container._store_lock is None
    data_dir = container.settings.data_dir
    after_close = _snapshot(data_dir)
    assert after_close["assets"] == []
    assert after_close["staging"] == []
    # The cancelled collection had already placed its copies; they are not
    # referenced by any asset row and are the next owner's to reclaim.
    assert after_close["objects"]

    second = Container(container.settings)
    second.start()
    try:
        document = second.jobs.public(job_id)
        assert document["state"] == "INTERRUPTED"
        assert document["error"]["code"] == "RESTARTED"
        recovered = _snapshot(data_dir)
        assert recovered["objects"] == []
        assert recovered["staging"] == []
        assert recovered["quarantine"]
    finally:
        second.close()


async def test_preparation_blocked_at_shutdown_leaves_no_durable_change(
    tmp_path: Path,
) -> None:
    """The claim/input-preparation barrier stays inside the ownership period."""
    app = _build_app(tmp_path)
    container = app.state.container
    entered = threading.Event()
    allow = threading.Event()
    real_build = container.jobs.build_plan

    def held_build(claim):
        entered.set()
        assert allow.wait(20)
        return real_build(claim)

    container.jobs.build_plan = held_build
    container.dispatcher.cancel_grace_seconds = 10.0
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    exiting: asyncio.Task | None = None
    try:
        async with _client(app) as api:
            imported = await api.post(
                "/v1/assets",
                params={"project_id": "demo", "filename": "input.png"},
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "t01-preparation-input",
                },
                content=fixtures.png_checkerboard(),
            )
            assert imported.status_code == 201, imported.text
            job_id = await _submit_async(
                api, "t01-preparation", input_asset_ids=[imported.json()["id"]]
            )
            assert await asyncio.to_thread(entered.wait, 20), (
                "the claim/input preparation was never reached"
            )

        exiting = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.sleep(0.2)
        assert not exiting.done(), "shutdown released the store before preparation ended"
        assert container._store_lock is not None
        before = _snapshot(container.settings.data_dir)
        assert before["jobs"][0][1] == "PREPARING"
        allow.set()
        await exiting
        exiting = None
    finally:
        allow.set()
        if exiting is not None:
            await exiting
        if container._store_lock is not None:
            await lifespan.__aexit__(None, None, None)

    after = _snapshot(container.settings.data_dir)
    assert after["jobs"] == before["jobs"]
    assert after["assets"] == before["assets"]
    assert after["slots"] == before["slots"]
    assert after["staging"] == []

    second = Container(container.settings)
    second.start()
    try:
        document = second.jobs.public(job_id)
        assert document["state"] == "INTERRUPTED"
        assert document["error"]["code"] == "RESTARTED"
        recovered = _snapshot(container.settings.data_dir)
        assert recovered["staging"] == []
        assert recovered["objects"] == before["objects"]
    finally:
        second.close()


# ---------------------------------------------------------------------------
# T02 — the adapter output is charged before its bytes exist
# ---------------------------------------------------------------------------
def test_audit_budget_rejects_the_mock_output_with_zero_fragments(
    tmp_path: Path,
) -> None:
    """cap 100 B, reserve 1 B: a normal mock-image job is DISK_FULL, 0 assets."""
    config = base_config(limits={"store_bytes": AUDIT_BUDGET + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "t02-audit-budget")
        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "DISK_FULL", final
    assert final["artifact_ids"] == []
    assert peak["value"] <= AUDIT_BUDGET, peak
    assert container.objects.usage() == 0
    assert container.objects.reserved_bytes == 0
    assert list(container.objects.staging_dir.iterdir()) == []
    assert _temp_files(container.objects) == []
    assert objects_files(container.settings.data_dir) == []
    with sqlite3.connect(db_path(container.settings.data_dir)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_exact_fit_mock_generation_succeeds_and_settles(tmp_path: Path) -> None:
    """510 B covers the 255 B staging output plus the 255 B placement copy."""
    config = base_config(limits={"store_bytes": 511, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "t02-exact-fit")
        final = wait_terminal(api, OPERATOR, accepted["id"])
        content = download(api, OPERATOR, final["artifact_ids"][0])

    assert final["state"] == "SUCCEEDED", final
    assert final["artifact_ids"]
    assert peak["value"] <= 510, peak
    assert container.objects.usage() == MOCK_IMAGE_BYTES
    assert container.objects.reserved_bytes == 0
    assert container.objects.capacity_used() == MOCK_IMAGE_BYTES
    assert list(container.objects.staging_dir.iterdir()) == []
    assert _temp_files(container.objects) == []
    assert content.status_code == 200
    assert parse_png(content.content)["width"] > 0


def test_concurrent_upload_and_generation_with_private_inputs_stay_in_budget(
    tmp_path: Path,
) -> None:
    """Generation, a private input copy and an upload share one ledger."""
    budget = 760
    config = base_config(limits={"store_bytes": budget + 1, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    entered = threading.Event()
    release = threading.Event()

    async def held_after_execute(_claim, _result) -> None:
        entered.set()
        await asyncio.to_thread(release.wait, 20)

    container.dispatcher._after_execute = held_after_execute
    try:
        with _capacity_sampler(container.objects) as peak, TestClient(app) as api:
            imported = import_asset(
                api, OPERATOR, "t02-private-input", fixtures.png_checkerboard(),
                filename="input.png",
            )
            assert imported.status_code == 201, imported.text
            accepted = submit_ok(
                api,
                OPERATOR,
                "t02-concurrent-generation",
                input_asset_ids=[imported.json()["id"]],
            )
            deadline = time.monotonic() + 20
            while not entered.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert entered.is_set(), "the generation never reached post-processing"
            # The staged output and the private input are on disk now; a second
            # upload must still fit in the same budget.
            other = import_asset(
                api, OPERATOR, "t02-concurrent-upload", fixtures.png_checkerboard(),
                filename="other.png",
            )
            assert other.status_code == 201, other.text
            release.set()
            final = wait_terminal(api, OPERATOR, accepted["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert peak["value"] <= budget, peak
        assert container.objects.capacity_used() <= budget
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []
        assert _temp_files(container.objects) == []
    finally:
        release.set()


def test_failure_cancel_and_restart_reclaim_the_staging_budget(tmp_path: Path) -> None:
    """Every non-success path returns the reservation and startup reclaims."""
    config = base_config(limits={"store_bytes": 511, "reserve_bytes": 1})
    app = _build_app(tmp_path, config=config)
    container = app.state.container
    data_dir = container.settings.data_dir
    with TestClient(app) as api:
        failed = submit_ok(api, OPERATOR, "t02-failure", simulate="failure")
        failed_final = wait_terminal(api, OPERATOR, failed["id"])
        assert failed_final["state"] == "FAILED", failed_final
        assert failed_final["error"]["code"] == "UPSTREAM_ERROR"
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []

        stalled = submit_ok(api, OPERATOR, "t02-cancel", simulate="stall")
        wait_job(api, OPERATOR, stalled["id"], ("RUNNING",))
        cancelled = api.post(f"/v1/jobs/{stalled['id']}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200, cancelled.text
        cancelled_final = wait_terminal(api, OPERATOR, stalled["id"])
        assert cancelled_final["state"] == "CANCELLED", cancelled_final
        assert container.objects.usage() == 0
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.staging_dir.iterdir()) == []

        # Simulate a crash that left a gated staging tree behind: the next
        # owner must remove it and start with a clean ledger.
        fence = str(uuid.uuid4())
        staging = container.objects.new_staging(fence)
        write_artifact(staging, "partial.bin", b"x" * 100)
        assert container.objects.usage() == 100

    assert (data_dir / "staging" / fence).exists()
    restarted = _build_app(tmp_path, config=config)
    with TestClient(restarted) as api:
        recovered = restarted.state.container
        assert list(recovered.objects.staging_dir.iterdir()) == []
        assert recovered.objects.usage() == 0
        assert recovered.objects.reserved_bytes == 0
        normal = submit_ok(api, OPERATOR, "t02-after-restart")
        final = wait_terminal(api, OPERATOR, normal["id"])
        assert final["state"] == "SUCCEEDED", final
        assert recovered.objects.usage() == MOCK_IMAGE_BYTES
        assert recovered.objects.reserved_bytes == 0


# ---------------------------------------------------------------------------
# T03 — one readiness deadline governs GETs, load and cancellation
# ---------------------------------------------------------------------------
def _audio_job(api, key: str, *, duration: float = 1, prompt: str = "t03"):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": prompt, "duration": duration},
        },
    )


def _audio_paths(stack) -> list[str]:
    return [request.url.path for request in stack.upstream.requests]


def _delay_upstream(stack, path: str, delay: float) -> list[str]:
    """Delay one upstream path and record that the GET was issued.

    A request cancelled at the readiness deadline never reaches the inner
    upstream handler, so the completed-request list cannot prove it was sent.
    The issued list is recorded before the delay.
    """
    transport = stack.adapter.client._transport
    respond = transport.handler
    issued: list[str] = []

    async def handler(request):
        if stack.unit.is_active() and request.url.path == path:
            issued.append(request.url.path)
            await asyncio.sleep(delay)
        return respond(request)

    transport.handler = handler
    return issued


def test_slow_health_crossing_the_window_never_loads_or_generates(
    tmp_path: Path,
) -> None:
    with audio_stack(tmp_path, readiness_seconds=0.05) as stack:
        issued = _delay_upstream(stack, "/health", 0.15)
        accepted = _audio_job(stack.api, "t03-slow-health")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        # The slow /health was issued once and cancelled at the window; it did
        # not complete inside the inner upstream, so assert the issued path.
        assert issued == ["/health"]
        paths = _audio_paths(stack)
        assert paths.count("/models") == 0
        assert paths.count("/models/load") == 0
        assert paths.count("/audio/generate") == 0


def test_slow_models_crossing_the_window_never_loads_or_generates(
    tmp_path: Path,
) -> None:
    with audio_stack(tmp_path, readiness_seconds=0.05) as stack:
        issued = _delay_upstream(stack, "/models", 0.15)
        accepted = _audio_job(stack.api, "t03-slow-models")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert issued == ["/models"]
        paths = _audio_paths(stack)
        assert paths.count("/health") == 1
        # /models was cancelled at the window and never completed upstream.
        assert paths.count("/models/load") == 0
        assert paths.count("/audio/generate") == 0


@pytest.mark.parametrize("status", [401, 403])
def test_auth_denial_then_catalogue_disconnect_is_one_health(
    tmp_path: Path, status: int
) -> None:
    with audio_stack(tmp_path, readiness_seconds=0.2) as stack:
        transport = stack.adapter.client._transport
        respond = transport.handler
        paths: list[str] = []

        def handler(request):
            if stack.unit.is_active():
                paths.append(request.url.path)
                if request.url.path == "/health":
                    return httpx.Response(status)
                if request.url.path == "/models":
                    raise httpx.ConnectError("fixture catalogue disconnect", request=request)
            return respond(request)

        transport.handler = handler
        accepted = _audio_job(stack.api, f"t03-auth-{status}")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        # The explicit answer is preserved: one health GET, no catalogue GET,
        # no load and no generation.
        assert paths.count("/health") == 1, paths
        assert paths.count("/models") == 0, paths
        assert paths.count("/models/load") == 0
        assert paths.count("/audio/generate") == 0


def test_read_timeout_during_readiness_is_not_retried(tmp_path: Path) -> None:
    with audio_stack(tmp_path, readiness_seconds=1.0) as stack:
        transport = stack.adapter.client._transport
        respond = transport.handler
        paths: list[str] = []

        def handler(request):
            if stack.unit.is_active() and request.url.path == "/health":
                paths.append(request.url.path)
                raise httpx.ReadTimeout("fixture read timeout", request=request)
            return respond(request)

        transport.handler = handler
        accepted = _audio_job(stack.api, "t03-read-timeout")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert paths.count("/health") == 1
        assert _audio_paths(stack).count("/models/load") == 0
        assert _audio_paths(stack).count("/audio/generate") == 0


def test_cancellation_during_a_slow_health_response_is_terminal(tmp_path: Path) -> None:
    with audio_stack(tmp_path, readiness_seconds=5.0) as stack:
        transport = stack.adapter.client._transport
        respond = transport.handler
        entered = threading.Event()

        async def handler(request):
            if stack.unit.is_active() and request.url.path == "/health":
                entered.set()
                await asyncio.sleep(2.0)
            return respond(request)

        transport.handler = handler
        accepted = _audio_job(stack.api, "t03-cancel-slow-health")
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]
        assert entered.wait(5), "the slow health probe was never entered"

        cancelled = stack.api.post(f"/v1/jobs/{job_id}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200, cancelled.text
        final = wait_terminal(stack.api, OPERATOR, job_id)

        assert final["state"] == "CANCELLED", final
        assert final["error"] is None
        assert _audio_paths(stack).count("/models/load") == 0
        assert _audio_paths(stack).count("/audio/generate") == 0


def test_success_inside_the_window_loads_and_generates_once(tmp_path: Path) -> None:
    with audio_stack(tmp_path, readiness_seconds=2.0) as stack:
        _delay_upstream(stack, "/health", 0.15)
        accepted = _audio_job(stack.api, "t03-inside-window")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        paths = _audio_paths(stack)
        assert paths.count("/health") == 1
        assert paths.count("/models") == 1
        assert paths.count("/models/load") == 1
        assert paths.count("/audio/generate") == 1
        assert paths.index("/models/load") < paths.index("/audio/generate")
        content = stack.api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content[:4] == b"RIFF"
        assert content.content[8:12] == b"WAVE"


# ---------------------------------------------------------------------------
# T04 — a qualified load publishes the observed capability even if generate fails
# ---------------------------------------------------------------------------
def _duration_bounds(api) -> dict:
    response = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()["input_schema"]["properties"]["duration"]


def test_failed_generation_after_a_qualified_load_keeps_the_observed_maximum(
    tmp_path: Path,
) -> None:
    with audio_stack(tmp_path, idle_seconds=60) as stack:
        stack.upstream.fail_generate = True
        accepted = _audio_job(stack.api, "t04-failed-generate")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "UPSTREAM_ERROR"
        assert final["artifact_ids"] == []

        rest = _duration_bounds(stack.api)
        assert rest["maximum"] == 3.0
        assert rest["default"] == 3.0
        adapter = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert adapter["maximum"] == 3.0
        assert adapter["default"] == 3.0

        paths = _audio_paths(stack)
        assert paths.count("/models/load") == 1
        assert paths.count("/audio/generate") == 1
        assert stack.unit.start_calls == 1

        # Reading the capability is a local registry read: no extra probe.
        requests_before = len(stack.upstream.requests)
        assert _duration_bounds(stack.api)["maximum"] == 3.0
        assert len(stack.upstream.requests) == requests_before

        rejected = _audio_job(stack.api, "t04-over-limit", duration=4)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["code"] == "INVALID_INPUT"
        assert len(stack.upstream.requests) == requests_before
        assert stack.unit.start_calls == 1


def test_failed_load_keeps_the_configured_maximum(tmp_path: Path) -> None:
    with audio_stack(tmp_path, idle_seconds=60) as stack:
        stack.upstream.fail_load = True
        accepted = _audio_job(stack.api, "t04-failed-load")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "UPSTREAM_ERROR"
        rest = _duration_bounds(stack.api)
        assert rest["maximum"] == 30.0
        adapter = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert adapter["maximum"] == 30.0
        assert stack.adapter.qualified is False
        assert _audio_paths(stack).count("/audio/generate") == 0

        # An unqualified failure never publishes the merely observed bound.
        accepted_four = _audio_job(stack.api, "t04-four-seconds", duration=4)
        assert accepted_four.status_code == 202, accepted_four.text


# ---------------------------------------------------------------------------
# T05 — the CPU lane progresses while a GPU stop is held
# ---------------------------------------------------------------------------
CPU_MODELS = [
    {"id": "mock-image", "lane": "gpu", "peak_vram_mib": 1024},
    {"id": "mock-audio", "lane": "cpu"},
    {"id": "mock-mesh", "lane": "cpu"},
]


class HeldStop(FakeUnitController):
    """A unit whose ``stop`` blocks until the test releases it."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.entered = threading.Event()
        self.release = threading.Event()

    def stop(self, grace_seconds: float) -> None:
        self.entered.set()
        assert self.release.wait(20), "the test never released the stop"
        super().stop(grace_seconds)


def test_two_cpu_jobs_and_a_cpu_cancel_settle_while_a_gpu_stop_is_held(
    tmp_path: Path,
) -> None:
    unit = HeldStop(GPU_UNIT)
    with gpu_stack(tmp_path, unit=unit, models=CPU_MODELS) as stack:
        gpu = submit_ok(stack.api, OPERATOR, "t05-held-gpu", simulate="stall")
        wait_job(stack.api, OPERATOR, gpu["id"], ("RUNNING",))
        cancel = stack.api.post(f"/v1/jobs/{gpu['id']}/cancel", headers=OPERATOR)
        assert cancel.status_code == 200, cancel.text
        assert unit.entered.wait(10), "the GPU stop was never entered"
        starts_before = unit.start_calls
        assert starts_before == 1
        try:
            first = submit_ok(stack.api, OPERATOR, "t05-cpu-one", model="mock-audio")
            second = submit_ok(stack.api, OPERATOR, "t05-cpu-two", model="mock-mesh")
            first_final = wait_terminal(stack.api, OPERATOR, first["id"])
            second_final = wait_terminal(stack.api, OPERATOR, second["id"])
            assert first_final["state"] == "SUCCEEDED", first_final
            assert second_final["state"] == "SUCCEEDED", second_final
            assert first_final["artifact_ids"]
            assert second_final["artifact_ids"]

            third = submit_ok(
                stack.api, OPERATOR, "t05-cpu-cancel", model="mock-audio",
                simulate="stall",
            )
            wait_job(stack.api, OPERATOR, third["id"], ("RUNNING",))
            cancelled = stack.api.post(
                f"/v1/jobs/{third['id']}/cancel", headers=OPERATOR
            )
            assert cancelled.status_code == 200, cancelled.text
            third_final = wait_terminal(stack.api, OPERATOR, third["id"])
            assert third_final["state"] == "CANCELLED", third_final
            assert third_final["artifact_ids"] == []

            # The held GPU stop has not settled, no new GPU work started and
            # the next GPU job waits for the stop confirmation.
            assert get_job(stack.api, OPERATOR, gpu["id"])["state"] == "CANCELLING"
            next_gpu = submit_ok(stack.api, OPERATOR, "t05-next-gpu")
            waiting = wait_job(stack.api, OPERATOR, next_gpu["id"], ("QUEUED",))
            assert waiting["state"] == "QUEUED"
            time.sleep(1.2)  # more than one dispatcher tick
            assert get_job(stack.api, OPERATOR, next_gpu["id"])["state"] == "QUEUED"
            assert unit.start_calls == starts_before == 1
            assert unit.is_active() is True
        finally:
            unit.release.set()

        gpu_final = wait_terminal(stack.api, OPERATOR, gpu["id"])
        assert gpu_final["state"] == "CANCELLED", gpu_final
        assert gpu_final["artifact_ids"] == []
        next_final = wait_terminal(stack.api, OPERATOR, next_gpu["id"])
        assert next_final["state"] == "SUCCEEDED", next_final
        assert next_final["artifact_ids"]
        assert unit.start_calls == 2


def test_a_quarantining_gpu_stop_does_not_block_the_cpu_lane(tmp_path: Path) -> None:
    class FailingStop(HeldStop):
        def stop(self, grace_seconds: float) -> None:
            self.entered.set()
            assert self.release.wait(20), "the test never released the stop"
            raise UnitError("fixture stop failed")

    unit = FailingStop(GPU_UNIT)
    with gpu_stack(tmp_path, unit=unit, models=CPU_MODELS) as stack:
        gpu = submit_ok(stack.api, OPERATOR, "t05-quarantine-gpu", simulate="stall")
        wait_job(stack.api, OPERATOR, gpu["id"], ("RUNNING",))
        cancel = stack.api.post(f"/v1/jobs/{gpu['id']}/cancel", headers=OPERATOR)
        assert cancel.status_code == 200, cancel.text
        assert unit.entered.wait(10), "the failing GPU stop was never entered"
        starts_before = unit.start_calls
        try:
            cpu = submit_ok(stack.api, OPERATOR, "t05-quarantine-cpu", model="mock-audio")
            cpu_final = wait_terminal(stack.api, OPERATOR, cpu["id"])
            assert cpu_final["state"] == "SUCCEEDED", cpu_final
            assert cpu_final["artifact_ids"]
        finally:
            unit.release.set()

        failed = wait_terminal(stack.api, OPERATOR, gpu["id"])
        assert failed["state"] == "FAILED", failed
        assert failed["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert failed["artifact_ids"] == []
        gpu_state = stack.api.get("/v1/gpu", headers=OPERATOR)
        assert gpu_state.status_code == 200
        assert gpu_state.json()["state"] == "QUARANTINED"

        blocked = submit_ok(stack.api, OPERATOR, "t05-after-quarantine")
        waiting = wait_job(stack.api, OPERATOR, blocked["id"], ("QUEUED",))
        assert waiting["state"] == "QUEUED"
        assert unit.start_calls == starts_before

        still_cpu = submit_ok(
            stack.api, OPERATOR, "t05-quarantine-cpu-two", model="mock-mesh"
        )
        still_final = wait_terminal(stack.api, OPERATOR, still_cpu["id"])
        assert still_final["state"] == "SUCCEEDED", still_final


# ---------------------------------------------------------------------------
# T06 — one normal progress write per fence per tick, immediate transitions
# ---------------------------------------------------------------------------
def _freeze_monotonic(container, value: float = 1000.0) -> dict[str, float]:
    clock = {"value": value}
    container.clock.monotonic = lambda: clock["value"]  # type: ignore[method-assign]
    return clock


async def test_stage_changes_in_one_fixed_tick_are_rate_limited(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    container = app.state.container
    clock = _freeze_monotonic(container)
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            job_id = await _submit_async(api, "t06-rate-limit")
            claim = container.jobs.claim("cpu", "cpu:0")
            assert claim is not None and claim.job_id == job_id
            # The PREPARING -> RUNNING transition is immediate and records one
            # normal progress write; let the marker age before the measurement.
            assert container.jobs.record_progress(
                job_id, claim.fence, Progress("RUNNING", "start", 1.0)
            )
            assert container.jobs.public(job_id)["state"] == "RUNNING"
            clock["value"] += 2.0
            before = container.jobs.public(job_id)["revision"]

            accepted = [
                container.jobs.record_progress(
                    job_id, claim.fence, Progress("RUNNING", f"phase_{index}", 40.0 + index)
                )
                for index in range(4)
            ]
            assert accepted.count(True) == 1, accepted
            assert container.jobs.public(job_id)["revision"] == before + 1

            # The next clock tick admits exactly one more normal write.
            clock["value"] += 2.0
            assert container.jobs.record_progress(
                job_id, claim.fence, Progress("RUNNING", "phase_next", 60.0)
            )
            assert container.jobs.public(job_id)["revision"] == before + 2

            container.jobs.fail(job_id, claim.fence, "INTERNAL", "fixture cleanup")
            assert _marks(container, job_id) == []


async def test_loading_and_running_are_immediate_and_stale_fences_are_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(Dispatcher, "start", lambda self: None)
    app = _build_app(tmp_path)
    container = app.state.container
    _freeze_monotonic(container)
    async with app.router.lifespan_context(app):
        async with _client(app) as api:
            job_id = await _submit_async(api, "t06-transitions")
            claim = container.jobs.claim("cpu", "cpu:0")
            assert claim is not None and claim.job_id == job_id

            # A normal PREPARING write records once; a second stage in the same
            # tick does not.  Requeueing clears the fence history.
            assert container.jobs.record_progress(
                job_id, claim.fence, Progress("PREPARING", "prepare", 1.0)
            )
            assert not container.jobs.record_progress(
                job_id, claim.fence, Progress("PREPARING", "prepare_two", 2.0)
            )
            assert _marks(container, job_id)
            assert container.jobs.requeue(job_id, claim.fence, "gpu_offline")
            assert container.jobs.public(job_id)["state"] == "QUEUED"
            assert _marks(container, job_id) == []

            # The stale fence is refused and leaves no marker behind.
            assert not container.jobs.record_progress(
                job_id, claim.fence, Progress("RUNNING", "stale", 50.0)
            )
            assert _marks(container, job_id) == []

            # A genuine state transition is immediate even inside one tick.
            second = container.jobs.claim("cpu", "cpu:0")
            assert second is not None and second.fence != claim.fence
            assert container.jobs.record_progress(
                job_id, second.fence, Progress("LOADING", "loading", None)
            )
            assert container.jobs.public(job_id)["state"] == "LOADING"
            assert container.jobs.record_progress(
                job_id, second.fence, Progress("RUNNING", "running", 5.0)
            )
            assert container.jobs.public(job_id)["state"] == "RUNNING"
            # The new fence's own transition set its marker; a normal write in
            # the same tick is limited, so the new fence is not unthrottled.
            assert not container.jobs.record_progress(
                job_id, second.fence, Progress("RUNNING", "fresh", 50.0)
            )
            assert _marks(container, job_id)
            container.jobs.fail(job_id, second.fence, "INTERNAL", "fixture cleanup")
            assert _marks(container, job_id) == []


def test_success_failure_and_cancel_leave_no_progress_marker(tmp_path: Path) -> None:
    app = _build_app(tmp_path)
    container = app.state.container
    with TestClient(app) as api:
        succeeded = submit_ok(api, OPERATOR, "t06-success")
        succeeded_final = wait_terminal(api, OPERATOR, succeeded["id"])
        assert succeeded_final["state"] == "SUCCEEDED", succeeded_final
        assert _marks(container, succeeded["id"]) == []

        failed = submit_ok(api, OPERATOR, "t06-failure", simulate="failure")
        failed_final = wait_terminal(api, OPERATOR, failed["id"])
        assert failed_final["state"] == "FAILED", failed_final
        assert _marks(container, failed["id"]) == []

        cancelled = submit_ok(api, OPERATOR, "t06-cancel", simulate="stall")
        wait_job(api, OPERATOR, cancelled["id"], ("RUNNING",))
        response = api.post(f"/v1/jobs/{cancelled['id']}/cancel", headers=OPERATOR)
        assert response.status_code == 200, response.text
        cancelled_final = wait_terminal(api, OPERATOR, cancelled["id"])
        assert cancelled_final["state"] == "CANCELLED", cancelled_final
        assert _marks(container, cancelled["id"]) == []

        assert container.jobs._progress_marks == {}
