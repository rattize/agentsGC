"""Re-audit 2f601bc regressions S01–S09.

Each test turns one corrected observation from
``audit/recheck-2f601bc/FINDINGS.md`` into an assertion.  The regressions drive
the real application, ``RuntimeService``, ``StableAudioAdapter`` and
``ObjectStore``; only the external world is faked (a dedicated systemd unit,
NVML and the upstream HTTP service).  Standard runs stay offline, model-free and
never touch CUDA, systemd, a model weight or the network.

The mapping to findings is recorded in
``tests/integration/RECHECK2_REGRESSIONS.md``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.contracts.runtime import ArtifactCandidate, Result, RuntimeFault
from studio.core.config import LimitsSettings
from studio.runtime.fake import FakeAdapter
from studio.runtime.nvml import FakeGpuObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import FakeUnitController, UnitError
from studio.storage import objects as objects_module
from studio.storage.objects import ObjectStore, StorageError
from tests.integration.recheck_support import (
    AUDIO_MODEL,
    AUDIO_TOKEN,
    GPU_UNIT,
    audio_stack,
    count_adapter_calls,
    gpu_stack,
    png_chunk,
)
from tests.integration.support import (
    OPERATOR,
    assert_contract,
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


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _audio_job(api, key: str, *, duration: float = 1, prompt: str = "recheck2"):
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


def _model_duration(api) -> dict:
    response = api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()["input_schema"]["properties"]["duration"]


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
        time.sleep(0.005)
    raise AssertionError(f"job {job_id} did not wait on {reason}; last={last}")


def _patched_app(tmp_path: Path, config: dict):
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


def _install_writer_fixture(container):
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


# ---------------------------------------------------------------------------
# S01 — HTTP readiness after the managed unit start
# ---------------------------------------------------------------------------
def test_delayed_listener_starts_once_and_publishes_one_wav(tmp_path) -> None:
    with audio_stack(tmp_path, readiness_seconds=2.0) as stack:
        assert stack.unit.start_calls == 0
        stack.refusals.update(armed=True, remaining=1)

        accepted = _audio_job(stack.api, "s01-delayed")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert stack.unit.is_active() is True
        assert stack.refusals["remaining"] == 0
        paths = _audio_paths(stack)
        assert paths.count("/models/load") == 1
        assert paths.count("/audio/generate") == 1
        assert paths.index("/models/load") < paths.index("/audio/generate")
        assert all(
            request.headers.get("authorization") == f"Bearer {AUDIO_TOKEN}"
            for request in stack.upstream.requests
        )
        content = stack.api.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content[:4] == b"RIFF"
        assert content.content[8:12] == b"WAVE"


def test_persistent_refusal_reclaims_the_worker_without_load_or_generate(
    tmp_path,
) -> None:
    with audio_stack(tmp_path, readiness_seconds=0.1) as stack:
        stack.refusals.update(armed=True, remaining=10_000)

        accepted = _audio_job(stack.api, "s01-persistent")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 1
        # Runtime owns and reclaims the worker it started.
        assert stack.unit.is_active() is False
        assert stack.unit.stop_calls
        paths = _audio_paths(stack)
        assert "/models/load" not in paths
        assert paths.count("/audio/generate") == 0


def test_rejected_credentials_never_reach_load_or_generate(tmp_path) -> None:
    with audio_stack(
        tmp_path, service_token="a-different-service-token-000000000001"
    ) as stack:
        accepted = _audio_job(stack.api, "s01-credentials")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 1
        paths = _audio_paths(stack)
        assert paths.count("/health") == 1
        # T03: an explicit 401 from /health is preserved and the catalogue is
        # not requested; the rejected answer must not be hidden by a second GET.
        assert paths.count("/models") == 0
        assert "/models/load" not in paths
        assert paths.count("/audio/generate") == 0
        # The adapter sent its configured bearer; the service rejected it.
        assert stack.upstream.requests
        assert all(
            request.headers.get("authorization") == f"Bearer {AUDIO_TOKEN}"
            for request in stack.upstream.requests
        )


def test_cancellation_during_readiness_is_terminal_without_generate(tmp_path) -> None:
    with audio_stack(tmp_path, readiness_seconds=0.5) as stack:
        stack.refusals.update(armed=True, remaining=10_000)
        accepted = _audio_job(stack.api, "s01-cancel-readiness")
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]
        assert stack.refusals["attempted"].wait(5)

        cancelled = stack.api.post(f"/v1/jobs/{job_id}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200, cancelled.text
        final = wait_terminal(stack.api, OPERATOR, job_id)

        assert final["state"] == "CANCELLED", final
        assert final["error"] is None
        assert stack.unit.is_active() is False
        paths = _audio_paths(stack)
        assert "/models/load" not in paths
        assert paths.count("/audio/generate") == 0


# ---------------------------------------------------------------------------
# S02 — a matching non-loopback endpoint is rejected before any probe
# ---------------------------------------------------------------------------
def test_matching_non_loopback_endpoint_never_starts_or_probes(tmp_path) -> None:
    endpoint = "http://fixture-not-loopback.invalid:9"
    with audio_stack(tmp_path, endpoint=endpoint) as stack:
        assert stack.container.runtime_degraded is True
        assert AUDIO_MODEL in stack.container.invalid_backends

        # Runtime is never started: no unit action, no cgroup query.
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.unit.cgroup_calls == 0
        assert stack.unit.is_active_calls == 0
        assert stack.upstream.requests == []

        backends = stack.api.get("/v1/backends", headers=OPERATOR)
        assert backends.status_code == 200, backends.text
        item = next(
            entry for entry in backends.json()["items"] if entry["id"] == AUDIO_MODEL
        )
        assert item["health"] == "offline"
        assert stack.upstream.requests == []

        assert _model_duration(stack.api)["maximum"] == 30.0
        model = stack.api.get(f"/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR)
        assert model.json()["availability"] == "unhealthy"
        rejected = _audio_job(stack.api, "s02-non-loopback")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []

        # The CPU lane still serves while the GPU backend is unprobed.
        mock = submit_ok(stack.api, OPERATOR, "s02-cpu-still-serves")
        assert wait_terminal(stack.api, OPERATOR, mock["id"])["state"] == "SUCCEEDED"
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []


# ---------------------------------------------------------------------------
# S03 — the global device identity and every binding must name one GPU
# ---------------------------------------------------------------------------
def test_global_and_binding_gpu_mismatch_refuses_start_without_side_effects(
    tmp_path,
) -> None:
    mismatch = tmp_path / "mismatch"
    with audio_stack(
        mismatch, binding={"device_uuid": "GPU-9999-fixture"}
    ) as stack:
        assert stack.container.runtime_degraded is True
        assert AUDIO_MODEL in stack.container.invalid_backends
        assert stack.unit.start_calls == 0
        assert stack.unit.stop_calls == []
        assert stack.unit.cgroup_calls == 0
        assert stack.unit.is_active_calls == 0
        assert stack.upstream.requests == []

        rejected = _audio_job(stack.api, "s03-mismatch")
        assert rejected.status_code == 503, rejected.text
        assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
        assert stack.unit.start_calls == 0
        assert stack.upstream.requests == []


def test_matching_global_and_binding_identity_starts_once(tmp_path) -> None:
    with audio_stack(tmp_path / "matching") as stack:
        assert stack.container.runtime_degraded is False
        accepted = _audio_job(stack.api, "s03-matching")
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])

        assert final["state"] == "SUCCEEDED", final
        assert stack.unit.start_calls == 1
        assert _audio_paths(stack).count("/audio/generate") == 1


def test_runtime_itself_refuses_a_mismatched_global_and_binding_identity(
    tmp_path,
) -> None:
    """S03 below Core: the observer's UUID and the binding's UUID must agree."""

    async def run() -> None:
        unit = FakeUnitController(GPU_UNIT)
        settings = {
            "mode": "nvml",
            "device_uuid": "GPU-observed-fixture",
            "lock_path": str(tmp_path / "gpu.lock"),
            "units": {"mock": GPU_UNIT},
            "backends": {
                "mock": {
                    "unit": GPU_UNIT,
                    "device_uuid": "GPU-bound-fixture",
                }
            },
            "recovery_grace_seconds": 0.04,
        }
        runtime = RuntimeService(
            settings,
            {"mock": FakeAdapter("mock")},
            observer=FakeGpuObserver(free_mib=24000, temperature_c=50),
            units={GPU_UNIT: unit},
            auto_monitor=False,
        )
        try:
            with pytest.raises(RuntimeFault) as excinfo:
                await runtime.start()
            assert excinfo.value.code == "INTERNAL"
            assert unit.start_calls == 0
            assert unit.stop_calls == []
            assert unit.cgroup_calls == 0
            assert unit.is_active_calls == 0
        finally:
            await runtime.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# S04 — historical attribution is not current pre-stop completeness
# ---------------------------------------------------------------------------
class TransientEvidence(FakeUnitController):
    """The cgroup read works normally but fails during the pre-stop window."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fail_pre_stop = False

    def cgroup_pids(self):
        if self.fail_pre_stop and self.is_active():
            raise UnitError("fixture pre-stop cgroup observation failed")
        return super().cgroup_pids()


def test_pid_turnover_with_a_failed_pre_stop_read_quarantines_and_recovers(
    tmp_path,
) -> None:
    unit = TransientEvidence(GPU_UNIT)
    observer = FakeGpuObserver(total_mib=24576, free_mib=24000, temperature_c=50)
    with gpu_stack(tmp_path, unit=unit, observer=observer) as stack:
        original_run = stack.adapter.run

        async def run(plan, emit):
            # A complete read attributes PID 8101 while the worker is running.
            unit.add_pids(8101)
            observer.add_compute_pid(8101)
            first = await stack.runtime.status()
            assert first["external_compute_count"] == 0
            # The worker's PID turns over and the pre-stop read will fail.
            observer.remove_compute_pid(8101)
            unit.add_pids(8102)
            observer.add_compute_pid(8102)
            unit.fail_pre_stop = True
            return await original_run(plan, emit)

        stack.adapter.run = run
        accepted = submit_ok(stack.api, OPERATOR, "s04-pid-turnover")
        final = wait_terminal(stack.api, OPERATOR, accepted["id"])

        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "CLEANUP_UNVERIFIED"
        assert final["artifact_ids"] == []
        assert unit.stop_calls
        gpu = stack.api.get("/v1/gpu", headers=OPERATOR)
        assert gpu.status_code == 200
        assert_contract("Gpu", gpu.json())
        assert gpu.json()["state"] == "QUARANTINED"

        starts = unit.start_calls
        blocked = submit_ok(stack.api, OPERATOR, "s04-while-quarantined")
        waiting = wait_job(stack.api, OPERATOR, blocked["id"], ("QUEUED",))
        assert waiting["state"] == "QUEUED"
        assert unit.start_calls == starts

    # A clean restart with the leaked context gone recovers the GPU.
    config = base_config(
        models=[{"id": "mock-image", "lane": "gpu", "peak_vram_mib": 1024}],
        runtime={"idle_seconds": 0, "recovery_grace_seconds": 0.04},
    )
    with running_app(tmp_path, config=config) as (api, _container):
        recovered = api.get("/v1/gpu", headers=OPERATOR)
        assert recovered.status_code == 200
        assert recovered.json()["state"] != "QUARANTINED"
        job = submit_ok(api, OPERATOR, "s04-after-clean-restart")
        final = wait_terminal(api, OPERATOR, job["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]


# ---------------------------------------------------------------------------
# S05 — temp → object rename stays inside one capacity ledger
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


def _temp_files(store: ObjectStore) -> list[Path]:
    prefix = objects_module.TEMP_PREFIX
    return [path for path in store.root.rglob(f"{prefix}*") if path.is_file()]


def test_rename_during_the_capacity_scan_cannot_over_commit(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    size = len(payload)
    limit = 2 * size - 1
    store = _store(tmp_path, limit)
    first_before_write = threading.Event()
    second_prechecked = threading.Event()
    first_pre_rename = threading.Event()
    scan_seen = threading.Event()
    scanning_temp = threading.Event()
    temporary: list[Path] = []
    real_finalise = store._finalise_temp
    real_check = store._check_capacity
    real_usage = store.usage
    real_write = objects_module._write_all
    real_lstat = os.lstat
    local = threading.local()

    def pause_first_write(fd, data):
        if not first_before_write.is_set():
            first_before_write.set()
            assert second_prechecked.wait(5)
        real_write(fd, data)

    def gate_second_precheck(probe_size: int) -> None:
        real_check(probe_size)
        if first_before_write.is_set() and not getattr(local, "gated", False):
            local.gated = True
            second_prechecked.set()
            assert first_pre_rename.wait(5)

    def pause_first_rename(temp, target, **kwargs):
        if not temporary:
            temporary.append(temp)
            first_pre_rename.set()
            assert scan_seen.wait(5)
            real_finalise(temp, target, **kwargs)
        else:
            real_finalise(temp, target, **kwargs)

    def scan() -> int:
        total = real_usage()
        if getattr(local, "gated", False) and not getattr(local, "scanned", False):
            local.scanned = True
            scan_seen.set()
        return total

    def stat_during_rename(path, *args, **kwargs):
        if temporary and Path(path) == temporary[0] and not scanning_temp.is_set():
            scanning_temp.set()
            scan_seen.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    real_lstat(path)
                except OSError:
                    break
                time.sleep(0.005)
        return real_lstat(path, *args, **kwargs)

    store._finalise_temp = pause_first_rename
    store._check_capacity = gate_second_precheck
    store.usage = scan
    saved: list = []
    rejected: list[StorageError] = []

    def writer() -> None:
        try:
            saved.append(store.put_bytes(payload))
        except StorageError as exc:
            rejected.append(exc)

    with (
        patch("studio.storage.objects._write_all", side_effect=pause_first_write),
        patch("studio.storage.objects.os.lstat", side_effect=stat_during_rename),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(writer)
        assert first_before_write.wait(5)
        second = pool.submit(writer)
        first.result(timeout=30)
        second.result(timeout=30)

    assert len(saved) == 1, saved
    assert [exc.code for exc in rejected] == ["DISK_FULL"]
    assert store.usage() <= limit
    assert store.reserved_bytes == 0
    assert _temp_files(store) == []


def test_normal_mixed_upload_and_generation_stay_within_the_budget(tmp_path) -> None:
    payload = fixtures.png_checkerboard()
    size = len(payload)
    limit = 8 * size
    config = base_config(limits={"store_bytes": limit + 1, "reserve_bytes": 1})
    with running_app(tmp_path, config=config) as (client, container):
        imported = import_asset(
            client, OPERATOR, "s05-mixed-upload", payload, filename="mixed.png"
        )
        assert imported.status_code == 201, imported.text

        accepted = submit_ok(client, OPERATOR, "s05-mixed-generation")
        final = wait_terminal(client, OPERATOR, accepted["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert container.objects.usage() <= limit
        assert container.objects.reserved_bytes == 0
        assert _temp_files(container.objects) == []
        assert list(container.objects.incoming_dir.iterdir()) == []
        content = client.get(
            f"/v1/assets/{imported.json()['id']}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content == payload


# ---------------------------------------------------------------------------
# S06 — a successful load publishes the observed capability immediately
# ---------------------------------------------------------------------------
def test_first_load_publishes_the_observed_maximum_without_a_backend_get(
    tmp_path,
) -> None:
    with audio_stack(tmp_path, readiness_seconds=1.0) as stack:
        before = _model_duration(stack.api)
        assert before["maximum"] == 30.0
        assert before["minimum"] <= before["default"] <= before["maximum"]

        probes = {"count": 0}
        original = stack.container.refresh_availability

        async def counting_refresh():
            probes["count"] += 1
            return await original()

        stack.container.refresh_availability = counting_refresh

        accepted = _audio_job(stack.api, "s06-first-load", duration=1)
        assert accepted.status_code == 202, accepted.text
        final = wait_terminal(stack.api, OPERATOR, accepted.json()["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]

        # No diagnostic GET /v1/backends was needed: the load itself published
        # the observed 3 s maximum and a 3 s default.
        after = _model_duration(stack.api)
        assert after["maximum"] == 3.0
        assert after["default"] == 3.0
        assert after["minimum"] <= after["default"] <= after["maximum"]
        assert probes["count"] == 0

        local = stack.adapter.describe()[0]["input_schema"]["properties"]["duration"]
        assert local["maximum"] == after["maximum"]
        assert local["default"] == after["default"]

        generates = _audio_paths(stack).count("/audio/generate")
        assert generates == 1
        oversized = _audio_job(stack.api, "s06-oversized", duration=4)
        assert oversized.status_code == 422, oversized.text
        assert oversized.json()["code"] == "INVALID_INPUT"
        assert _audio_paths(stack).count("/audio/generate") == generates

        at_limit = _audio_job(stack.api, "s06-at-limit", duration=3)
        assert at_limit.status_code == 202, at_limit.text
        assert wait_terminal(stack.api, OPERATOR, at_limit.json()["id"])["state"] == (
            "SUCCEEDED"
        )
        sent = [
            json.loads(request.content)["duration"]
            for request in stack.upstream.requests
            if request.url.path == "/audio/generate"
        ]
        assert sent == [1.0, 3.0]


# ---------------------------------------------------------------------------
# S07 — a missing sample before side effects is a requeue
# ---------------------------------------------------------------------------
def test_one_missing_sample_requeues_then_succeeds(tmp_path) -> None:
    with gpu_stack(tmp_path) as stack:
        counts = count_adapter_calls(stack.adapter)
        fired = {"value": False}

        async def after_admit(_claim, _plan):
            if not fired["value"]:
                fired["value"] = True
                stack.observer.fail(1)

        stack.container.dispatcher._after_admit = after_admit
        accepted = submit_ok(stack.api, OPERATOR, "s07-one-missing")
        waiting = _wait_queued_reason(stack.api, accepted["id"], "gpu_offline")

        assert fired["value"] is True
        assert waiting["artifact_ids"] == []
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}

        final = wait_terminal(stack.api, OPERATOR, accepted["id"])
        assert final["state"] == "SUCCEEDED", final
        assert final["artifact_ids"]
        assert stack.unit.start_calls == 1
        assert counts == {"load": 1, "run": 1}


def test_persistent_missing_sample_expires_the_gpu_wait(tmp_path) -> None:
    with gpu_stack(tmp_path, limits={"gpu_wait_seconds": 3}) as stack:
        counts = count_adapter_calls(stack.adapter)

        async def after_admit(_claim, _plan):
            stack.observer.fail(1)

        stack.container.dispatcher._after_admit = after_admit
        accepted = submit_ok(stack.api, OPERATOR, "s07-persistent-missing")
        waiting = _wait_queued_reason(stack.api, accepted["id"], "gpu_offline")
        assert waiting["artifact_ids"] == []
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}

        final = wait_terminal(stack.api, OPERATOR, accepted["id"])
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "RESOURCE_WAIT_EXPIRED"
        assert final["artifact_ids"] == []
        assert stack.unit.start_calls == 0
        assert counts == {"load": 0, "run": 0}


# ---------------------------------------------------------------------------
# S08 — a busy writer past the timeout still settles the claim deadline
# ---------------------------------------------------------------------------
def test_writer_hold_past_the_busy_timeout_is_a_timeout(tmp_path) -> None:
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    data_dir = tmp_path / "data"
    app, container = _patched_app(tmp_path, config)
    barrier, allow, entered = _install_writer_fixture(container)

    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "s08-busy-timeout")
        assert barrier.wait(5)
        locked = threading.Event()
        writer = threading.Thread(
            target=_hold_writer_lock, args=(data_dir, entered, 5.4, locked)
        )
        writer.start()
        assert locked.wait(5)
        allow.set()
        writer.join(timeout=20)
        assert not writer.is_alive()

        final = wait_terminal(api, OPERATOR, accepted["id"], timeout=30)

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "TIMEOUT"
    assert final["artifact_ids"] == []
    assert objects_files(data_dir) == []
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 0


def test_cancel_before_a_busy_writer_stays_cancelled(tmp_path) -> None:
    config = base_config(models=[{"id": "mock-image", "timeout_seconds": 1}])
    data_dir = tmp_path / "data"
    app, container = _patched_app(tmp_path, config)
    barrier, allow, entered = _install_writer_fixture(container)

    with TestClient(app) as api:
        accepted = submit_ok(api, OPERATOR, "s08-cancel-busy-writer")
        assert barrier.wait(5)
        cancelled = api.post(
            f"/v1/jobs/{accepted['id']}/cancel", headers=OPERATOR
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["state"] == "CANCELLING"

        locked = threading.Event()
        writer = threading.Thread(
            target=_hold_writer_lock, args=(data_dir, entered, 2.5, locked)
        )
        writer.start()
        assert locked.wait(5)
        allow.set()
        writer.join(timeout=20)
        assert not writer.is_alive()

        final = wait_terminal(api, OPERATOR, accepted["id"], timeout=30)

    assert final["state"] == "CANCELLED", final
    assert final["error"] is None
    assert final["artifact_ids"] == []
    assert objects_files(data_dir) == []
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 0


# ---------------------------------------------------------------------------
# S09 — mandatory palette and bounded deflate
# ---------------------------------------------------------------------------
def _indexed_png(
    palette: bytes | None = b"\x00\x00\x00\xff\xff\xff",
    *,
    width: int = 1,
    height: int = 1,
    bit_depth: int = 8,
    interlace: int = 0,
    raw: bytes = b"\x00\x01",
    palette_after_idat: bool = False,
) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 3, 0, 0, interlace)
    chunks: list[tuple[bytes, bytes]] = [(b"IHDR", ihdr)]
    if palette is not None and not palette_after_idat:
        chunks.append((b"PLTE", palette))
    chunks.append((b"IDAT", zlib.compress(raw, 9)))
    if palette is not None and palette_after_idat:
        chunks.append((b"PLTE", palette))
    chunks.append((b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        png_chunk(tag, body) for tag, body in chunks
    )


def _corrupt_deflate_png() -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", b"not a zlib stream")
        + png_chunk(b"IEND", b"")
    )


def _adam7_gray_8(width: int, height: int) -> bytes:
    passes = (
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    )
    raw = bytearray()
    for x0, y0, dx, dy in passes:
        pass_width = (width - x0 + dx - 1) // dx if width > x0 else 0
        pass_height = (height - y0 + dy - 1) // dy if height > y0 else 0
        if pass_width <= 0 or pass_height <= 0:
            continue
        for _ in range(pass_height):
            raw.append(0)
            raw.extend(bytes([7]) * pass_width)
    return bytes(raw)


def test_import_rejects_a_missing_palette_and_a_corrupt_deflate(tmp_path) -> None:
    with running_app(tmp_path) as (client, container):
        cases = (
            ("indexed.png", _indexed_png(None)),
            ("deflate.png", _corrupt_deflate_png()),
        )
        for index, (name, payload) in enumerate(cases):
            response = import_asset(
                client, OPERATOR, f"s09-invalid-{index}", payload, filename=name
            )
            assert response.status_code == 422, (name, response.text)
            assert response.json()["code"] == "INVALID_INPUT"
        assert query_one(tmp_path / "data", "SELECT COUNT(*) FROM assets") == 0
        assert list(container.objects.incoming_dir.iterdir()) == []


def test_import_accepts_valid_indexed_and_adam7_pngs(tmp_path) -> None:
    indexed = _indexed_png()
    adam7 = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(
            b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 0, 0, 0, 1)
        )
        + png_chunk(b"IDAT", zlib.compress(_adam7_gray_8(8, 8), 9))
        + png_chunk(b"IEND", b"")
    )
    with running_app(tmp_path) as (client, _container):
        for index, (name, payload) in enumerate(
            (("indexed.png", indexed), ("adam7.png", adam7))
        ):
            accepted = import_asset(
                client, OPERATOR, f"s09-valid-{index}", payload, filename=name
            )
            assert accepted.status_code == 201, (name, accepted.text)
            asset = accepted.json()
            assert_contract("Asset", asset)
            content = client.get(
                f"/v1/assets/{asset['id']}/content", headers=OPERATOR
            )
            assert content.status_code == 200
            assert content.content == payload
            inspection = client.get(
                f"/v1/assets/{asset['id']}/inspection", headers=OPERATOR
            )
            assert inspection.status_code == 200
            if name == "indexed.png":
                assert inspection.json()["metadata"]["color_type"] == 3


def _corrupt_png_run(payload: bytes):
    async def run(plan, emit):
        (plan.staging / "out.png").write_bytes(payload)
        artifact = ArtifactCandidate(
            "out.png", "source", "png", "image/png", None, (), {}
        )
        return Result((artifact,), None, None, {})

    return run


def test_generated_corrupt_png_is_artifact_invalid(tmp_path) -> None:
    data_dir = tmp_path / "data"
    with running_app(tmp_path) as (client, container):
        container.adapters["mock"].run = _corrupt_png_run(_corrupt_deflate_png())
        accepted = submit_ok(client, OPERATOR, "s09-generated-corrupt")
        final = wait_terminal(client, OPERATOR, accepted["id"])

    assert final["state"] == "FAILED", final
    assert final["error"]["code"] == "ARTIFACT_INVALID"
    assert final["artifact_ids"] == []
    assert objects_files(data_dir) == []
    assert query_one(data_dir, "SELECT COUNT(*) FROM assets") == 0
