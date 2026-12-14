"""CS-10: LOADING is persisted, fenced and never reported for warm runs."""

from __future__ import annotations

import asyncio
import uuid

from studio.contracts.runtime import Progress
from studio.core.dispatch import Dispatcher
from tests.core.fakes import (
    FakeAdapter,
    FakeClock,
    FakeRuntime,
    build_container,
    core_app,
    seed_job,
)

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
MODEL = {"id": "mock-image", "version": "1"}


def _submit(container, key: str) -> str:
    principal = container.settings.principal("operator")
    return container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}},
        key,
    )["id"]


def _get(client, job_id: str) -> dict:
    response = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
    assert response.status_code == 200
    return response.json()


def test_loading_is_persisted_and_visible_over_rest(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        submitted = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "loading-rest-01"},
            json={"project_id": "demo", "model": MODEL, "parameters": {"prompt": "cold"}},
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        claim = container.jobs.claim("cpu", "cpu:0")
        assert claim is not None
        emit = container.dispatcher._emitter(job_id, claim.fence)

        asyncio.run(emit(Progress(phase="LOADING", stage="loading", percent=None)))
        document = _get(client, job_id)
        assert document["state"] == "LOADING"
        loading_revision = document["revision"]
        assert loading_revision >= 2

        asyncio.run(emit(Progress(phase="RUNNING", stage="running", percent=10.0)))
        document = _get(client, job_id)
        assert document["state"] == "RUNNING"
        assert document["revision"] > loading_revision

        # A stale fence cannot move the state or revision.
        stale = str(uuid.uuid4())
        assert not container.jobs.record_progress(
            job_id, stale, Progress(phase="LOADING", stage="loading", percent=None)
        )
        assert _get(client, job_id)["revision"] == document["revision"]

        # Cancel intent freezes progress immediately.
        cancelled = client.post(f"/v1/jobs/{job_id}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "CANCELLING"
        frozen = _get(client, job_id)["revision"]
        assert not container.jobs.record_progress(
            job_id, claim.fence, Progress(phase="RUNNING", stage="running", percent=50.0)
        )
        assert _get(client, job_id)["revision"] == frozen


class RecordingDispatcher(Dispatcher):
    def __init__(self, container) -> None:
        super().__init__(container)
        self.observed: list[tuple[str, str | None]] = []

    def _emitter(self, job_id: str, fence: str):
        emit = super()._emitter(job_id, fence)

        async def wrapped(progress: Progress) -> None:
            await emit(progress)
            self.observed.append((progress.phase, self.container.jobs.state_of(job_id)))

        return wrapped


async def test_warm_run_never_reports_loading(tmp_path) -> None:
    runtime = FakeRuntime(emit_loading=False)
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "warm-loading-01")
    dispatcher = RecordingDispatcher(container)
    await dispatcher.tick()
    await dispatcher.drain()
    assert container.jobs.public(job)["state"] == "SUCCEEDED"
    phases = [phase for phase, _ in dispatcher.observed]
    states = [state for _, state in dispatcher.observed]
    assert "LOADING" not in phases
    assert "LOADING" not in states
    assert "RUNNING" in states
    await dispatcher.close()


async def test_cancel_during_loading(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "cancel-loading-01")
    runtime.script(job, hold_at="LOADING")
    dispatcher = container.dispatcher
    await dispatcher.tick()
    await runtime.wait_paused(job)
    assert container.jobs.public(job)["state"] == "LOADING"

    principal = container.settings.principal("operator")
    assert container.jobs.request_cancel(principal, job)["state"] == "CANCELLING"
    await dispatcher.tick()
    await dispatcher.drain()
    document = container.jobs.public(job)
    assert document["state"] == "CANCELLED"
    assert document["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job) == []
    await dispatcher.close()


def test_restart_interrupts_a_persisted_loading_job(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    fence = str(uuid.uuid4())
    job = seed_job(container, state="LOADING", fence=fence, slot_id="cpu:0")
    container.jobs.recover_after_restart()
    document = container.jobs.public(job)
    assert document["state"] == "INTERRUPTED"
    assert document["error"]["code"] == "RESTARTED"
    with container.db.connect() as connection:
        assert connection.execute(
            "SELECT job_id FROM slots WHERE slot_id = 'cpu:0'"
        ).fetchone()[0] is None


def test_loading_progress_is_throttled_and_terminal_marks_clear(tmp_path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    job = _submit(container, "loading-throttle-01")
    claim = container.jobs.claim("cpu", "cpu:0")
    assert claim is not None
    assert container.jobs.record_progress(
        job, claim.fence, Progress("LOADING", "loading", None)
    )
    assert container.jobs.public(job)["state"] == "LOADING"
    revision = container.jobs.public(job)["revision"]
    assert not container.jobs.record_progress(
        job, claim.fence, Progress("LOADING", "loading", 5.0)
    )
    assert container.jobs.public(job)["revision"] == revision

    clock.advance(2)
    assert container.jobs.record_progress(
        job, claim.fence, Progress("LOADING", "loading", 5.0)
    )
    assert container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "running", 10.0)
    )
    assert not container.jobs.record_progress(
        job, claim.fence, Progress("LOADING", "loading", 20.0)
    )
    assert container.jobs.fail(job, claim.fence, "INTERNAL", "failed")
    assert not container.jobs.record_progress(
        job, claim.fence, Progress("RUNNING", "running", 30.0)
    )
    assert not container.jobs._progress_marks
