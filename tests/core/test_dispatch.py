"""A04/A05: lanes, fairness, admission, progress fencing and cancellation."""

from __future__ import annotations

import asyncio
import time

from studio.contracts.runtime import Progress, RuntimeFault
from studio.core.dispatch import Dispatcher
from tests.core.fakes import (
    FakeAdapter,
    FakeClock,
    FakeRuntime,
    build_container,
    core_app,
)

MODEL = {"id": "mock-image", "version": "1"}
OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}


def _submit(container, key: str, *, priority: str = "normal", model: dict | None = None) -> str:
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {
            "project_id": "demo",
            "model": model or MODEL,
            "parameters": {"prompt": key},
            "priority": priority,
        },
        key,
    )
    return job["id"]


def _state(container, job_id: str) -> str:
    return container.jobs.public(job_id)["state"]


def _fence(container, job_id: str) -> str:
    return container.jobs.row(job_id)["fence"]


async def test_gpu_lane_is_exclusive(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    jobs = [_submit(container, f"gpu-key-{index:04d}") for index in range(3)]
    dispatcher = container.dispatcher
    for _ in range(3):
        await dispatcher.tick()
        await dispatcher.drain()
    assert runtime.max_active["gpu"] == 1
    assert runtime.executions == jobs
    assert all(_state(container, job) == "SUCCEEDED" for job in jobs)
    await dispatcher.close()


async def test_cpu_lane_runs_two_in_parallel(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="cpu"), clock=FakeClock()
    )
    jobs = [_submit(container, f"cpu-key-{index:04d}") for index in range(2)]
    for job in jobs:
        runtime.script(job, hold_at="RUNNING")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await asyncio.gather(*(runtime.wait_paused(job) for job in jobs))
    assert runtime.active["cpu"] == 2
    assert runtime.max_active["cpu"] == 2
    for job in jobs:
        runtime.release(job)
    await dispatcher.drain()
    assert all(_state(container, job) == "SUCCEEDED" for job in jobs)
    await dispatcher.close()


async def test_interactive_fairness(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    first = _submit(container, "fair-key-00001", priority="interactive")
    second = _submit(container, "fair-key-00002", priority="interactive")
    third = _submit(container, "fair-key-00003", priority="interactive")
    normal = _submit(container, "fair-key-00004", priority="normal")
    fourth = _submit(container, "fair-key-00005", priority="interactive")
    dispatcher = container.dispatcher
    for _ in range(5):
        await dispatcher.tick()
        await dispatcher.drain()
    assert runtime.executions == [first, second, third, normal, fourth]
    await dispatcher.close()


async def test_gpu_head_of_line_blocking(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    head = _submit(container, "head-key-00001")
    later = _submit(container, "head-key-00002")
    runtime.waits[head] = "gpu_external"
    deadline_before = container.jobs.row(head)["wait_deadline_at"]
    dispatcher = container.dispatcher

    await dispatcher.tick()
    # The GPU gate refresh and GPU lane scheduling run in a background tick so a
    # held stop or slow status cannot block the CPU lane; await it here.
    await dispatcher.drain()
    document = container.jobs.public(head)
    assert document["state"] == "QUEUED"
    assert document["wait_reason"] == "gpu_external"
    assert container.jobs.row(head)["wait_deadline_at"] == deadline_before
    assert _state(container, later) == "QUEUED"
    assert runtime.executions == []

    await dispatcher.tick()
    await dispatcher.drain()
    assert runtime.executions == [head]
    assert _state(container, head) == "SUCCEEDED"
    assert _state(container, later) == "QUEUED"
    await dispatcher.close()


async def test_wait_deadline_expiry(tmp_path) -> None:
    clock = FakeClock()
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=clock
    )
    job = _submit(container, "wait-key-00001")
    clock.advance(container.settings.limits.gpu_wait_seconds + 1)
    await container.dispatcher.tick()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "RESOURCE_WAIT_EXPIRED"
    assert runtime.executions == []
    await container.dispatcher.close()


async def test_cancel_while_queued(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "cancel-queued-1")
    principal = container.settings.principal("operator")
    document = container.jobs.request_cancel(principal, job)
    assert document["state"] == "CANCELLED"
    assert document["artifact_ids"] == []
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    assert runtime.executions == []
    await container.dispatcher.close()


async def _cancel_at(tmp_path, phase: str) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, f"cancel-{phase.lower()}-01")
    runtime.script(job, hold_at=phase)
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await runtime.wait_paused(job)
    fence = _fence(container, job)
    principal = container.settings.principal("operator")
    pending = container.jobs.request_cancel(principal, job)
    assert pending["state"] == "CANCELLING"
    await dispatcher.tick()
    await dispatcher.drain()
    final = container.jobs.public(job)
    assert final["state"] == "CANCELLED"
    assert final["artifact_ids"] == []
    assert final["error"] is None
    assert fence in runtime.cancel_calls
    assert (fence, False) in runtime.finish_calls
    assert container.assets.artifacts_for_job(job) == []
    await dispatcher.close()


async def test_cancel_at_loading(tmp_path) -> None:
    await _cancel_at(tmp_path, "LOADING")


async def test_cancel_at_running(tmp_path) -> None:
    await _cancel_at(tmp_path, "RUNNING")


async def test_cancel_at_post_processing_barrier(tmp_path) -> None:
    class CancellingDispatcher(Dispatcher):
        def __init__(self, container) -> None:
            super().__init__(container)
            self.principal = container.settings.principal("operator")

        async def _before_commit(self, job_id: str, fence: str) -> None:
            self.container.jobs.request_cancel(self.principal, job_id)

    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "cancel-post-01")
    dispatcher = CancellingDispatcher(container)
    await dispatcher.tick()
    await dispatcher.drain()
    final = container.jobs.public(job)
    assert final["state"] == "CANCELLED"
    assert final["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job) == []
    assert [p for p in container.objects.objects_dir.rglob("*") if p.is_file()] == []
    await dispatcher.close()


async def test_stale_fence_and_progress_throttle(tmp_path) -> None:
    clock = FakeClock()
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "progress-key-01")
    runtime.script(job, hold_at="RUNNING")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await runtime.wait_paused(job)
    fence = _fence(container, job)
    assert fence

    clock.advance(2)
    assert container.jobs.record_progress(job, fence, Progress("RUNNING", "running", 50.0))
    revision = container.jobs.public(job)["revision"]
    assert not container.jobs.record_progress(job, fence, Progress("RUNNING", "running", 40.0))
    assert not container.jobs.record_progress(job, fence, Progress("RUNNING", "running", 60.0))
    assert container.jobs.public(job)["revision"] == revision
    clock.advance(2)
    assert container.jobs.record_progress(job, fence, Progress("RUNNING", "running", 60.0))
    assert not container.jobs.record_progress(
        job, "00000000-0000-4000-8000-000000000000", Progress("RUNNING", "running", 99.0)
    )
    runtime.release(job)
    await dispatcher.drain()
    assert _state(container, job) == "SUCCEEDED"
    final = container.jobs.public(job)
    assert not container.jobs.record_progress(
        job, fence, Progress("RUNNING", "running", 100.0)
    )
    assert container.jobs.public(job)["revision"] == final["revision"]
    await dispatcher.close()


async def test_success_wins_and_later_cancel_is_idempotent(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock())
    job = _submit(container, "success-key-01")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    succeeded = container.jobs.public(job)
    assert succeeded["state"] == "SUCCEEDED"
    assert succeeded["artifact_ids"]
    # One tentative finish before publication plus one confirmation after the
    # durable commit, so the idle deadline starts after publication.  The fence
    # is cleared on success, so assert on the keep-warm sequence instead.
    warm = [call for call in runtime.finish_calls if call[1] is True]
    assert len(warm) == 2
    assert warm[0][0] == warm[1][0]
    assert _fence(container, job) is None
    principal = container.settings.principal("operator")
    after = container.jobs.request_cancel(principal, job)
    assert after["state"] == "SUCCEEDED"
    assert after["artifact_ids"] == succeeded["artifact_ids"]
    assert len(container.assets.artifacts_for_job(job)) == 2  # source + preview
    await dispatcher.close()


async def test_fault_mapping_and_quarantine(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(lane="gpu"), clock=FakeClock()
    )
    failed = _submit(container, "fault-key-00001")
    runtime.script(failed, fault="GPU_OOM")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(failed)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "GPU_OOM"
    assert any(not keep_warm for _, keep_warm in runtime.finish_calls)

    quarantined = _submit(container, "fault-key-00002")
    runtime.script(quarantined, fault="CLEANUP_UNVERIFIED")
    await dispatcher.tick()
    await dispatcher.drain()
    assert container.jobs.public(quarantined)["state"] == "FAILED"
    assert container.jobs.public(quarantined)["error"]["code"] == "CLEANUP_UNVERIFIED"

    runtime.status_document["state"] = "QUARANTINED"
    blocked = _submit(container, "fault-key-00003")
    await dispatcher.tick()
    await dispatcher.drain()
    assert container.jobs.public(blocked)["state"] == "QUEUED"

    runtime.status_document["state"] = "IDLE"
    await dispatcher.tick()
    await dispatcher.drain()
    assert container.jobs.public(blocked)["state"] == "SUCCEEDED"
    await dispatcher.close()


async def test_timeout_is_enforced(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "timeout-key-01")
    runtime.script(job, delay=2.0)
    with container.db.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET timeout_seconds = 1 WHERE id = ?", (job,)
        )
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "TIMEOUT"
    assert runtime.cancel_calls
    assert runtime.finish_calls
    assert all(not keep_warm for _, keep_warm in runtime.finish_calls)
    await dispatcher.close()


def test_degraded_runtime_start_keeps_api_alive(tmp_path) -> None:
    class FailingRuntime(FakeRuntime):
        async def start(self) -> None:
            raise RuntimeFault("CLEANUP_UNVERIFIED", "the worker was not recovered")

    with core_app(tmp_path, runtime=FailingRuntime()) as (client, container):
        assert container.runtime_degraded
        gpu = client.get("/v1/gpu", headers=OPERATOR)
        assert gpu.status_code == 200
        assert gpu.json()["state"] == "QUARANTINED"
        assert gpu.json()["reason"] == "CLEANUP_UNVERIFIED"
        assert client.get("/v1/models", headers=OPERATOR).status_code == 200
        assert client.get("/v1/projects", headers=OPERATOR).status_code == 200


def test_mock_pipeline_end_to_end(tmp_path) -> None:
    with core_app(tmp_path, start_dispatcher=True) as (client, container):
        container.dispatcher.tick_seconds = 0.05
        submitted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "e2e-key-000001"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "e2e"},
            },
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        deadline = time.time() + 5.0
        state = "QUEUED"
        while time.time() < deadline:
            state = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()["state"]
            if state in {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}:
                break
            time.sleep(0.05)
        assert state == "SUCCEEDED"
        final = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR).json()
        assert final["artifact_ids"]
        asset = client.get(
            f"/v1/assets/{final['artifact_ids'][0]}", headers=OPERATOR
        )
        assert asset.status_code == 200
        content = client.get(
            f"/v1/assets/{final['artifact_ids'][0]}/content", headers=OPERATOR
        )
        assert content.status_code == 200
        assert content.content.startswith(b"\x89PNG")
