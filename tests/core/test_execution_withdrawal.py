"""R03: a withdrawn admission on the latest sample is requeued safely."""

from __future__ import annotations

import asyncio

from studio.contracts.runtime import Plan
from studio.runtime.runtime import AdmissionWithdrawn
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}


class WithdrawingRuntime(FakeRuntime):
    async def execute(self, plan: Plan, emit):
        raise AdmissionWithdrawn("gpu_external")


def test_withdrawn_admission_requeues_without_publishing(tmp_path) -> None:
    runtime = WithdrawingRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": "withdraw"}},
        "withdraw-admission-01",
    )["id"]

    async def run() -> None:
        await container.dispatcher.tick()
        await container.dispatcher.drain()
        await container.dispatcher.close()

    asyncio.run(run())
    document = container.jobs.public(job)
    assert document["state"] == "QUEUED"
    assert document["wait_reason"] == "gpu_external"
    assert document["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job) == []
    staging = container.objects.staging_dir
    assert not staging.exists() or not any(staging.iterdir())
