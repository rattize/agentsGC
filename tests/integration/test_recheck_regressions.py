"""Re-audit regressions R01–R10.

Each test is written from the independent re-audit observation in
``audit/recheck-58e1d50/FINDINGS.md`` and drives the real application or
runtime path that produced it.  The mapping to findings is recorded in
``tests/integration/RECHECK_REGRESSIONS.md``.

Standard runs are offline, model-free and never touch CUDA, systemd, a model
weight or the network: a fake dedicated unit, a fake NVML observer and an
``httpx.MockTransport`` upstream stand in for the external world only.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.contracts.runtime import ArtifactCandidate, Result, RuntimeFault
from studio.core.clock import FakeClock
from studio.core.config import LimitsSettings
from studio.core.db import Database
from studio.core.registry import ModelDefinition
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController, UnitError
from studio.storage.objects import ObjectStore, StorageError
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    AUDIO_TOKEN,
    GPU_UNIT,
    audio_stack,
    build_png,
    count_adapter_calls,
    gpu_stack,
    png_rows,
)
from tests.integration.support import (
    AGENT,
    OPERATOR,
    REPO_ROOT,
    assert_contract,
    assert_error,
    base_config,
    db_path,
    import_asset,
    objects_files,
    query_one,
    running_app,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)

ALLOWED_ORIGIN = "http://127.0.0.1:5173"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _model(api, model_id: str) -> dict:
    response = api.get(f"/v1/models/{model_id}/1", headers=OPERATOR)
    assert response.status_code == 200, response.text
    document = response.json()
    assert_contract("Model", document)
    return document


def _audio_job(api, key: str, *, prompt: str = "managed cold start"):
    return api.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": prompt},
        },
    )


def _wait_queued_reason(api, job_id: str, reason: str, *, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        response = api.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] == "QUEUED" and last["wait_reason"] == reason:
            return last
        if last["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
            break
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not wait on {reason}; last={last}")


def _runtime_settings(tmp_path: Path, **overrides: object) -> dict[str, object]:
    settings: dict[str, object] = {
        "mode": "fake",
        "device_uuid": "GPU-0000-0000-0000-0000",
        "lock_path": str(tmp_path / "gpu.lock"),
        "unit": GPU_UNIT,
        "idle_seconds": 60,
        "thermal_limit_c": 80,
        "thermal_release_c": 75,
        "stop_grace_seconds": 15,
        "recovery_grace_seconds": 0.04,
        "cancel_grace_seconds": 10,
        "warm_vram_headroom_mib": 1024,
        "sample_interval_seconds": 2,
        "total_mib": 24576,
        "free_mib": 24000,
        "temperature_c": 50,
    }
    settings.update(overrides)
    return settings


async def _noop_emit(_progress) -> None:  # noqa: ANN001 - contract type
    return None


# ---------------------------------------------------------------------------
# R01 — managed Stable Audio cold start
# ---------------------------------------------------------------------------
def test_managed_cold_start_reaches_one_unit_start_and_publishes_a_wav(tmp_path) -> None:
    """Stopped unit → 202 → one owned start → qualified load → published WAV."""

    with audio_stack(tmp_path) as stack:
        # Startup reclaim stopped the previously active unit: the intended
        # managed cold state, not a failure.
        assert stack.unit.is_active() is False
        assert stack.unit.start_calls == 0

        model = _model(stack.api, AUDIO_MODEL)
        assert model["availability"] == "ready"
        assert stack.unit.start_calls == 0  # catalogue reads never start a unit

        accepted = _audio_job(stack.api, "r01-cold-first")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert stack.unit.is_active() is True

        # Qualification order: authenticated health, revision/catalogue, load,
        # then generation.  Every upstream call carried the bearer token.
        paths = stack.upstream.paths
        assert paths.count("/health") >= 1
        assert paths.count("/models") >= 1
        assert paths.index("/health") < paths.index("/models/load")
        assert paths.index("/models") < paths.index("/models/load")
        assert paths.index("/models/load") < paths.index("/audio/generate")
        assert all(
            request.headers.get("authorization") == f"Bearer {AUDIO_TOKEN}"
            for request in stack.upstream.requests
        )

        content = stack.api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200, content.text
        assert content.content[:4] == b"RIFF"
        assert content.content[8:12] == b"WAVE"


def test_idle_then_second_job_cold_starts_again(tmp_path) -> None:
    """After the idle window the unit is cold again and restarted once more."""

    with audio_stack(tmp_path, idle_seconds=0) as stack:
        first = _audio_job(stack.api, "r01-idle-first")
        assert first.status_code == 202, first.text
        assert wait_terminal(stack.api, OPERATOR, first.json()["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 1
        stops_after_first = len(stack.unit.stop_calls)

        second = _audio_job(stack.api, "r01-idle-second")
        assert second.status_code == 202, second.text
        final = wait_terminal(stack.api, OPERATOR, second.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert stack.unit.start_calls == 2
        assert len(stack.unit.stop_calls) > stops_after_first
        assert stack.upstream.paths.count("/models/load") == 2


def test_missing_credentials_are_503_with_zero_unit_starts(tmp_path) -> None:
    """A genuinely unusable backend must never be cold-started."""

    with audio_stack(tmp_path, token=None) as stack:
        assert _model(stack.api, AUDIO_MODEL)["availability"] == "unhealthy"
        rejected = _audio_job(stack.api, "r01-missing-credentials")

        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert rejected.headers.get("retry-after")
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []


def test_rest_and_adapter_publish_the_same_observed_duration_bound(tmp_path) -> None:
    """The observed upstream limit bounds the public schema (REST and MCP)."""

    with audio_stack(tmp_path) as stack:
        # Fixture service recovery, with no OS or network action.
        stack.unit.start()
        backends = stack.api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200, backends.text
        health = next(
            item["health"]
            for item in backends.json()["items"]
            if item["id"] == AUDIO_MODEL
        )
        assert health == "ok"

        model = _model(stack.api, AUDIO_MODEL)
        duration = model["input_schema"]["properties"]["duration"]
        assert duration["maximum"] == 3.0
        assert duration["minimum"] <= duration["default"] <= duration["maximum"]

        # ``get_model`` returns this document verbatim over MCP, so the local
        # adapter declaration is the single source both surfaces publish.
        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert (local["maximum"], local["default"]) == (
            duration["maximum"],
            duration["default"],
        )


# ---------------------------------------------------------------------------
# R02 — ownership cross-validation before any unit action
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "binding",
    [
        pytest.param({"unit": "creation-audio-other.service"}, id="unit"),
        pytest.param({"device_uuid": "GPU-9999-fixture"}, id="device-uuid"),
        pytest.param({"endpoint": "http://127.0.0.1:10"}, id="endpoint"),
    ],
)
def test_binding_mismatch_never_touches_the_unit_or_upstream(tmp_path, binding) -> None:
    with audio_stack(tmp_path, binding=binding) as stack:
        assert stack.container.runtime_degraded is True
        assert stack.container.invalid_backends == frozenset({AUDIO_MODEL})

        # No Runtime.start: no start, stop, reclaim or cgroup query.
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.unit.cgroup_calls == 0
        assert stack.unit.is_active_calls == 0
        assert stack.upstream.requests == []

        backends = stack.api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200, backends.text
        item = next(
            entry
            for entry in backends.json()["items"]
            if entry["id"] == AUDIO_MODEL
        )
        assert item["health"] == "offline"
        assert stack.upstream.requests == []

        assert _model(stack.api, AUDIO_MODEL)["availability"] == "unhealthy"
        rejected = _audio_job(stack.api, "r02-invalid-binding")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []

        # The CPU control plane still serves.
        assert stack.api.get("/v1/projects", headers=OPERATOR).status_code == 200
        mock = submit_ok(
            stack.api,
            OPERATOR,
            "r02-cpu-still-serves",
            model="mock-image",
            prompt="cpu control plane",
        )
        assert wait_terminal(stack.api, OPERATOR, mock["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []


# ---------------------------------------------------------------------------
# R03 — admission is re-evaluated immediately before start/reuse
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "collapse,expected",
    [
        pytest.param(lambda observer: observer.configure(free_mib=1), "gpu_memory", id="memory"),
        pytest.param(
            lambda observer: observer.configure(temperature_c=90), "gpu_thermal", id="thermal"
        ),
        pytest.param(lambda observer: observer.add_compute_pid(8080), "gpu_external", id="external"),
        # A missing sample before any side effect is a requeue, not a failure:
        # the job waits for ``gpu_offline`` and retries after recovery (S07).
        pytest.param(lambda observer: observer.fail(1), "gpu_offline", id="missing-sample"),
    ],
)
def test_execution_withdraws_a_collapsed_admission_without_starting(
    tmp_path, collapse, expected
) -> None:
    """Each condition is changed between ``admit`` and ``execute``."""

    async def run() -> None:
        observer = FakeGpuObserver(total_mib=24576, free_mib=24000, temperature_c=50)
        unit = FakeUnitController(GPU_UNIT)
        adapter = FakeAdapter("mock")
        runtime = RuntimeService(
            _runtime_settings(tmp_path),
            {"mock": adapter},
            clock=FakeClock(),
            observer=observer,
            units=unit,
            auto_monitor=False,
        )
        await runtime.start()
        try:
            plan = fake_plan(peak_vram_mib=1024, staging=tmp_path)
            assert await runtime.admit(plan) is None
            collapse(observer)

            with pytest.raises(RuntimeFault) as excinfo:
                await runtime.execute(plan, _noop_emit)

            assert getattr(excinfo.value, "wait_reason", None) == expected
            assert unit.start_calls == 0
            assert adapter.load_calls == []
            assert adapter.run_calls == []
        finally:
            await runtime.close()

    asyncio.run(run())


def test_core_requeues_a_withdrawn_admission_without_publishing(tmp_path) -> None:
    """End-to-end: the job waits instead of starting a unit or failing."""

    with gpu_stack(tmp_path) as stack:
        counts = count_adapter_calls(stack.adapter)
        original_admit = stack.runtime.admit
        state = {"collapsed": False}

        async def admit(plan):  # noqa: ANN001 - contract type
            reason = await original_admit(plan)
            if reason is None and not state["collapsed"]:
                # The GPU state collapses exactly between admit and execute.
                state["collapsed"] = True
                stack.observer.configure(free_mib=1)
            return reason

        stack.runtime.admit = admit
        accepted = submit_ok(stack.api, OPERATOR, "r03-app-withdrawal")
        waiting = _wait_queued_reason(stack.api, accepted["id"], "gpu_memory")

        assert state["collapsed"] is True
        assert waiting["artifact_ids"] == []
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}


# ---------------------------------------------------------------------------
# R04 — unknown pre-stop attribution cannot be a successful reclaim
# ---------------------------------------------------------------------------
class _CgroupUnavailableWhileActive(FakeUnitController):
    """The R04 fixture: attribution is unreadable while the unit runs."""

    def cgroup_pids(self):
        if self.is_active():
            raise UnitError("fixture cannot attribute the running worker")
        return super().cgroup_pids()


def test_unknown_pre_stop_attribution_quarantines_instead_of_succeeding(tmp_path) -> None:
    unit = _CgroupUnavailableWhileActive(GPU_UNIT)
    config = base_config(
        models=[{"id": "mock-image", "lane": "gpu", "peak_vram_mib": 1024}],
        runtime={"idle_seconds": 0, "recovery_grace_seconds": 0.04},
    )
    with gpu_stack(tmp_path, unit=unit) as stack:
        original_run = stack.adapter.run

        async def run(plan, emit):  # noqa: ANN001 - contract types
            # A compute context that survives the stop appears during the run.
            stack.observer.add_compute_pid(9001)
            return await original_run(plan, emit)

        stack.adapter.run = run
        accepted = submit_ok(stack.api, OPERATOR, "r04-unknown-attribution")
        final = wait_terminal(stack.api, OPERATOR, accepted["id"])

        # Not success: the stop could not be attributed.
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert final["artifact_ids"] == []
        assert unit.stop_calls  # the stop was attempted before quarantine

        gpu = stack.api.get("/v1/gpu", headers=OPERATOR)
        assert gpu.status_code == 200
        assert_contract("Gpu", gpu.json())
        assert gpu.json()["state"] == "QUARANTINED"

        # A later job must not start another worker while quarantined.
        starts = unit.start_calls
        second = submit_ok(stack.api, OPERATOR, "r04-while-quarantined")
        queued = wait_job(stack.api, OPERATOR, second["id"], ("QUEUED",))
        assert queued["state"] == "QUEUED"
        assert unit.start_calls == starts

    # A clean restart (operator released the external context) recovers.
    assert config["profiles"]["mock"]["runtime"]["idle_seconds"] == 0
    with running_app(tmp_path, config=config) as (api, container):
        recovered = api.get("/v1/gpu", headers=OPERATOR)
        assert recovered.status_code == 200
        assert recovered.json()["state"] != "QUARANTINED"
        job = submit_ok(api, OPERATOR, "r04-after-clean-restart")
        final = wait_terminal(api, OPERATOR, job["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]


# ---------------------------------------------------------------------------
# R06 — one capacity ledger for every concurrent writer
# ---------------------------------------------------------------------------
def _store(tmp_path: Path, budget: int) -> ObjectStore:
    settings = replace(
        LimitsSettings(),
        store_bytes=budget,
        reserve_bytes=0,
        max_artifacts=4,
        max_job_bytes=1024 * 1024,
    )
    store = ObjectStore(tmp_path / "store", settings)
    store.ensure_layout()
    return store


def test_concurrent_store_writers_cannot_exceed_the_budget(tmp_path) -> None:
    """The audit case: two writers pass the same quota check and over-commit."""

    payload = fixtures.png_checkerboard()
    budget = 2 * len(payload) - 1
    store = _store(tmp_path, budget)
    original = store._check_capacity
    gate = threading.Barrier(2)
    local = threading.local()

    def probe(size: int) -> None:
        original(size)
        if not getattr(local, "waited", False):
            local.waited = True
            gate.wait(timeout=10)

    store._check_capacity = probe
    outcomes: list[object] = []

    def write() -> None:
        try:
            outcomes.append(store.put_bytes(payload))
        except StorageError as error:
            outcomes.append(error.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: write(), range(2)))

    assert store.usage() <= budget
    assert store.usage() == len(payload)
    assert sum(1 for outcome in outcomes if not isinstance(outcome, str)) == 1
    assert "DISK_FULL" in outcomes
    assert list(store.incoming_dir.iterdir()) == []
    assert not [path for path in store.objects_dir.rglob(".tmp-*")]


def test_concurrent_http_uploads_never_exceed_the_budget(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    # One upload holds the incoming copy *and* the placed object (2S).  Four
    # concurrent uploads therefore fit at most one, and can never over-commit.
    budget = 2 * len(payload)
    config = base_config(limits={"store_bytes": budget + 1, "reserve_bytes": 1})

    def upload(client, index: int):
        return import_asset(
            client, OPERATOR, f"r06-concurrent-{index:02d}", payload, filename="up.png"
        )

    with running_app(tmp_path, config=config) as (client, container):
        barrier = threading.Barrier(4)

        def call(index: int):
            barrier.wait()
            return upload(client, index)

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = [
                future.result(timeout=30)
                for future in [pool.submit(call, index) for index in range(4)]
            ]

        assert container.objects.usage() <= budget
        statuses = [response.status_code for response in responses]
        assert set(statuses) <= {201, 503}, statuses
        assert statuses.count(201) <= 1, statuses
        assert 503 in statuses, statuses
        for response in responses:
            if response.status_code == 503:
                assert_error(response, status=503, code="DISK_FULL")
                assert response.headers.get("retry-after")
        assert container.objects.reserved_bytes == 0
        with container.db.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
                == statuses.count(201)
            )
        # No partial files survived the rejected writers.
        assert list(container.objects.incoming_dir.iterdir()) == []


def test_import_over_the_budget_is_503_and_keeps_existing_bytes(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    config = base_config(
        limits={"store_bytes": 2 * len(payload) + 1, "reserve_bytes": 1}
    )
    with running_app(tmp_path, config=config) as (client, container):
        first = import_asset(client, OPERATOR, "r06-first", payload, filename="first.png")
        assert first.status_code == 201, first.text
        stored = first.json()
        before = container.objects.usage()
        assert before == len(payload)

        rejected = import_asset(
            client, OPERATOR, "r06-second", payload, filename="second.png"
        )
        assert_error(rejected, status=503, code="DISK_FULL")
        assert rejected.headers.get("retry-after")

        assert container.objects.usage() == before
        assert list(container.objects.incoming_dir.iterdir()) == []
        content = client.get(
            f"/v1/assets/{stored['id']}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content == payload


def test_restart_reclaims_incoming_and_staging_bytes(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    config = base_config(
        limits={"store_bytes": 10 * len(payload) + 1, "reserve_bytes": 1}
    )
    with running_app(tmp_path, config=config) as (client, container):
        accepted = import_asset(
            client, OPERATOR, "r06-restart", payload, filename="kept.png"
        )
        assert accepted.status_code == 201, accepted.text
        stored = accepted.json()

        # A crash left an upload temp and a staging tree behind.
        leftover = container.objects.incoming_dir / ".tmp-fixture-incoming"
        leftover.write_bytes(b"x" * 1000)
        staging = container.objects.new_staging("fence-fixture-0001")
        (staging / "artifact.png").write_bytes(b"y" * 1000)
        assert container.objects.usage() == len(payload) + 2000

    with running_app(tmp_path, config=config) as (client, container):
        assert container.objects.usage() == len(payload)
        assert container.objects.reserved_bytes == 0
        assert list(container.objects.incoming_dir.iterdir()) == []
        assert list(container.objects.staging_dir.iterdir()) == []
        content = client.get(
            f"/v1/assets/{stored['id']}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content == payload


# ---------------------------------------------------------------------------
# R08 — the decompressed PNG stream must carry the declared scanlines
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name,payload",
    [
        pytest.param(
            "empty-stream", build_png(1, 1, 2, b""), id="empty-idat"
        ),
        pytest.param(
            "short-row",
            build_png(2, 2, 2, png_rows([b"\x01\x02\x03", b"\x04\x05"])),
            id="short-scanline",
        ),
        pytest.param(
            "extra-rows",
            build_png(1, 1, 0, png_rows([b"\x01", b"\x02"])),
            id="extra-scanline",
        ),
    ],
)
def test_incomplete_png_scanlines_are_rejected_by_the_import_boundary(
    tmp_path, name, payload
) -> None:
    with running_app(tmp_path) as (client, container):
        response = import_asset(
            client, OPERATOR, f"r08-{name}", payload, filename=f"{name}.png"
        )
        assert response.status_code == 422, response.text
        assert_error(
            response, status=422, code=response.json()["code"]
        )
        assert list(container.objects.incoming_dir.iterdir()) == []
        with container.db.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
            )


def test_valid_png_is_accepted_after_scanline_validation(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    with running_app(tmp_path) as (client, _container):
        accepted = import_asset(
            client, OPERATOR, "r08-valid", payload, filename="valid.png"
        )
        assert accepted.status_code == 201, accepted.text
        asset = accepted.json()
        assert_contract("Asset", asset)
        content = client.get(f"/v1/assets/{asset['id']}/content", headers=OPERATOR)
        assert content.status_code == 200
        assert content.content == payload


# ---------------------------------------------------------------------------
# R05 — the claim deadline survives SQLite writer contention
# ---------------------------------------------------------------------------
def _patched_app(tmp_path: Path, config: dict):
    """Build the real app and hand back its container before the lifespan."""

    write_config(tmp_path / "studio.yaml", config)
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=tmp_path / "studio.yaml",
        profile="mock",
    )
    return app, app.state.container


def _hold_writer_lock(
    data_dir: Path, entered: threading.Event, hold: float, locked: threading.Event
) -> None:
    with sqlite3.connect(db_path(data_dir)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        locked.set()
        assert entered.wait(5)
        time.sleep(hold)
        writer.rollback()


def _install_writer_fixture(
    container,
) -> tuple[threading.Event, threading.Event, threading.Event]:
    """Pause the dispatcher, then enter publication and block on the writer lock."""

    barrier = threading.Event()
    allow = threading.Event()
    entered = threading.Event()
    publish = container.assets.publish_success

    async def before_commit(_job_id: str, _fence: str) -> None:
        barrier.set()
        if not await asyncio.to_thread(allow.wait, 5):
            raise AssertionError("writer fixture did not reach the barrier")

    def publish_after_barrier(**kwargs):
        entered.set()
        return publish(**kwargs)

    container.dispatcher._before_commit = before_commit
    container.assets.publish_success = publish_after_barrier
    return barrier, allow, entered


def test_expired_claim_cannot_publish_after_writer_contention(tmp_path) -> None:
    """The audit case: a 1 s job publishes after a 1.25 s writer-lock wait."""

    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    data_dir = tmp_path / "data"
    app, container = _patched_app(tmp_path, config)
    barrier, allow, entered = _install_writer_fixture(container)

    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "r05-writer-contention")
        assert barrier.wait(5)
        locked = threading.Event()
        writer = threading.Thread(
            target=_hold_writer_lock, args=(data_dir, entered, 1.25, locked)
        )
        writer.start()
        # The writer lock is held before publication can enter it; the
        # dispatcher passes its pre-publication expiry check and then blocks in
        # BEGIN IMMEDIATE while the claim deadline elapses.
        assert locked.wait(5)
        allow.set()
        writer.join(timeout=20)
        assert not writer.is_alive()

        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "TIMEOUT"
    assert final["artifact_ids"] == []
    assert objects_files(data_dir) == []
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 0


def test_contended_but_unexpired_claim_still_publishes(tmp_path) -> None:
    """The guard must not reject a job that still has claim time left."""

    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 30}])
    data_dir = tmp_path / "data"
    app, container = _patched_app(tmp_path, config)
    barrier, allow, entered = _install_writer_fixture(container)

    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "r05-short-contention")
        assert barrier.wait(5)
        locked = threading.Event()
        writer = threading.Thread(
            target=_hold_writer_lock, args=(data_dir, entered, 0.2, locked)
        )
        writer.start()
        assert locked.wait(5)
        allow.set()
        writer.join(timeout=20)
        assert not writer.is_alive()

        final = wait_terminal(api, OPERATOR, accepted["id"])

    assert final["state"] == "SUCCEEDED", final
    assert len(final["artifact_ids"]) == 1
    # The mock image job publishes one source and one derived preview.
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 2


# ---------------------------------------------------------------------------
# R07 — a preview-only result is not a contract-valid success
# ---------------------------------------------------------------------------
def _preview_only_run(payload: bytes):
    async def run(plan, emit):  # noqa: ANN001 - contract types
        (plan.staging / "preview.png").write_bytes(payload)
        artifact = ArtifactCandidate(
            "preview.png", "preview", "png", "image/png", "image", (), {}
        )
        return Result((artifact,), None, None, {})

    return run


def _mixed_run(payload: bytes):
    async def run(plan, emit):  # noqa: ANN001 - contract types
        (plan.staging / "source.png").write_bytes(payload)
        (plan.staging / "preview.png").write_bytes(payload)
        artifacts = (
            ArtifactCandidate("source.png", "source", "png", "image/png", None, (), {}),
            ArtifactCandidate(
                "preview.png", "preview", "png", "image/png", "image", ("source.png",), {}
            ),
        )
        return Result(artifacts, None, None, {})

    return run


def test_preview_only_result_fails_without_publishing(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    data_dir = tmp_path / "data"
    with running_app(tmp_path) as (client, container):
        container.adapters["mock"].run = _preview_only_run(payload)
        accepted = submit_ok(client, OPERATOR, "r07-preview-only")
        final = wait_terminal(client, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "ARTIFACT_INVALID"
    assert final["artifact_ids"] == []
    assert objects_files(data_dir) == []
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 0


def test_mixed_source_and_preview_result_is_a_valid_job(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    with running_app(tmp_path) as (client, container):
        container.adapters["mock"].run = _mixed_run(payload)
        accepted = submit_ok(client, OPERATOR, "r07-mixed")
        final = wait_terminal(client, OPERATOR, accepted["id"])

        assert final["state"] == "SUCCEEDED", final
        assert_contract("Job", final)
        # Only the source artifact is summarised on the Job; the preview is
        # reached through inspection, exactly as the contract describes.
        assert len(final["artifact_ids"]) == 1
        source = client.get(
            f"/v1/assets/{final['artifact_ids'][0]}", headers=OPERATOR
        ).json()
        assert source["role"] == "source"

        inspected = client.get(
            f"/v1/assets/{source['id']}/inspection", headers=OPERATOR
        )
        assert inspected.status_code == 200, inspected.text
        assert_contract("Inspection", inspected.json())
        previews = inspected.json()["previews"]
        assert len(previews) == 1
        assert previews[0]["kind"] == "image"
        preview = client.get(
            f"/v1/assets/{previews[0]['asset_id']}", headers=OPERATOR
        ).json()
        assert preview["role"] == "preview"
        assert preview["parent_asset_ids"] == [source["id"]]


# ---------------------------------------------------------------------------
# R09 — a legacy queued row must compare the stored model digest
# ---------------------------------------------------------------------------
def _legacy_database(tmp_path: Path) -> Database:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    for name in ("0001_init.sql", "0002_session_credential.sql"):
        shutil.copy(REPO_ROOT / "migrations" / name, old_migrations / name)
    legacy = Database(data_dir / "studio.db", migrations_dir=old_migrations)
    assert legacy.initialize() == 2
    return legacy


def _seed_legacy_job(legacy: Database, definition: ModelDefinition, job_id: str) -> None:
    now = "2026-01-01T00:00:00.000Z"
    with legacy.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO projects(id, name, active) VALUES ('demo', 'Demo', 1)"
        )
        connection.execute(
            "INSERT OR IGNORE INTO principals(id, role, scopes_json, active)"
            " VALUES ('operator', 'operator', '[\"read\",\"generate\",\"asset:write\","
            "\"asset:delete\",\"session\"]', 1)"
        )
        connection.execute(
            "INSERT INTO jobs(id, project_id, principal_id, accept_seq, model_id,"
            " model_version, model_digest, model_json, backend_id, modality, mock,"
            " lane, state, priority, priority_rank, revision, wait_reason,"
            " progress_json, error_json, parameters_json, request_json, input_count,"
            " fence, timeout_seconds, wait_deadline_at, created_at, updated_at)"
            " VALUES (?, 'demo', 'operator', 1, 'mock-image', '1', ?, ?, 'mock',"
            " 'image', 1, 'cpu', 'QUEUED', 'normal', 1, 0, NULL, ?, NULL, ?, ?, 0,"
            " NULL, 60, NULL, ?, ?)",
            (
                job_id,
                definition.digest(),
                json.dumps(definition.to_public(), sort_keys=True),
                json.dumps({"stage": "queued", "percent": None}),
                json.dumps({"prompt": "legacy"}),
                json.dumps({"prompt": "legacy"}),
                now,
                now,
            ),
        )


def test_legacy_row_with_a_changed_model_is_not_executed(tmp_path) -> None:
    legacy = _legacy_database(tmp_path)
    config = base_config()
    app, container = _patched_app(tmp_path, config)

    current = container.registry.get("mock-image", "1")
    assert current is not None
    old_document = dict(current.to_public())
    old_document["resources"] = {
        **old_document["resources"],
        "timeout_seconds": 30,
    }
    old = ModelDefinition(document=old_document)
    assert old.digest() != current.digest()

    job_id = "00000000-0000-4000-8000-0000000000a9"
    _seed_legacy_job(legacy, old, job_id)
    counts = count_adapter_calls(container.adapters["mock"])

    with TestClient(app) as api:
        final = wait_terminal(api, OPERATOR, job_id)

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "MODEL_UNAVAILABLE"
    assert final["artifact_ids"] == []
    assert counts == {"load": 0, "run": 0}
    # The mismatched row is never backfilled with the current definition.
    assert (
        query_one(
            tmp_path / "data",
            "SELECT snapshot_fingerprint FROM jobs WHERE id = ?",
            (job_id,),
        )
        is None
    )


def test_legacy_row_with_the_same_model_runs_and_backfills(tmp_path) -> None:
    legacy = _legacy_database(tmp_path)
    config = base_config()
    app, container = _patched_app(tmp_path, config)

    current = container.registry.get("mock-image", "1")
    assert current is not None
    job_id = "00000000-0000-4000-8000-0000000000b7"
    _seed_legacy_job(legacy, current, job_id)

    with TestClient(app) as api:
        final = wait_terminal(api, OPERATOR, job_id)

    assert final["state"] == "SUCCEEDED", final
    assert final["artifact_ids"]
    assert (
        query_one(
            tmp_path / "data",
            "SELECT snapshot_fingerprint FROM jobs WHERE id = ?",
            (job_id,),
        )
        is not None
    )


# ---------------------------------------------------------------------------
# R10 — GET /v1/session enforces the declared ``session`` scope
# ---------------------------------------------------------------------------
def test_get_session_scope_matrix(tmp_path) -> None:
    config = base_config(allowed_origins=[ALLOWED_ORIGIN])
    token = OPERATOR["Authorization"].split()[1]
    with running_app(tmp_path, config=config) as (client, _container):
        # Missing and invalid authentication are 401, never 403.
        assert_error(client.get("/v1/session"), status=401, code="UNAUTHENTICATED")
        assert_error(
            client.get(
                "/v1/session",
                headers={"Authorization": "Bearer wrong-token-" + "0" * 32},
            ),
            status=401,
            code="UNAUTHENTICATED",
        )

        # Authenticated but without the ``session`` scope: 403.
        assert_error(
            client.get("/v1/session", headers=AGENT), status=403, code="FORBIDDEN"
        )

        # An operator bearer has the scope.
        bearer = client.get("/v1/session", headers=OPERATOR)
        assert bearer.status_code == 200, bearer.text
        assert_contract("Session", bearer.json())
        assert bearer.json()["role"] == "operator"

        # The cookie flow keeps working: the session carries the scope.
        login = client.post(
            "/v1/session", json={"token": token}, headers={"Origin": ALLOWED_ORIGIN}
        )
        assert login.status_code == 200, login.text
        cookie_view = client.get("/v1/session")
        assert cookie_view.status_code == 200, cookie_view.text
        assert cookie_view.json() == bearer.json()

        # DELETE /v1/session keeps its cookie-only 403 semantics.
        assert_error(
            client.delete("/v1/session", headers=OPERATOR),
            status=403,
            code="FORBIDDEN",
        )
