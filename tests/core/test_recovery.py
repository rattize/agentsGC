"""A06: startup recovery of interrupted jobs, slots, staging and orphans."""

from __future__ import annotations

import uuid

from studio.api import fixtures
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container, seed_job

RUNNING_STATES = ("PREPARING", "LOADING", "RUNNING", "POST_PROCESSING", "CANCELLING")


def test_recovery_after_restart(tmp_path) -> None:
    clock = FakeClock()
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=clock
    )
    operator = container.settings.principal("operator")

    seeded: dict[str, str] = {}
    slots = ["gpu:0", "cpu:0", "cpu:1", "remote:0"]
    for index, state in enumerate(RUNNING_STATES):
        fence = str(uuid.uuid4())
        seeded[state] = seed_job(
            container,
            state=state,
            fence=fence,
            slot_id=slots[index] if index < len(slots) else None,
        )
        staging = container.objects.new_staging(fence)
        (staging / "partial.bin").write_bytes(b"partial")

    queued = seed_job(container, state="QUEUED")
    succeeded = seed_job(container, state="SUCCEEDED")

    known = container.assets.import_asset(
        operator, "demo", "keep.png", fixtures.png_checkerboard(), "recovery-key-01"
    )
    orphan = container.objects.put_bytes(b"orphan-data")

    summary = container.jobs.recover_after_restart()

    for state, job_id in seeded.items():
        document = container.jobs.public(job_id)
        assert document["state"] == "INTERRUPTED", state
        assert document["error"] == {"code": "RESTARTED", "message": "Interrupted"}
    assert summary["interrupted"] == len(RUNNING_STATES)
    assert summary["queued"] == 1
    assert summary["slots_released"] == 4

    assert container.jobs.public(queued)["state"] == "QUEUED"
    assert container.jobs.public(succeeded)["state"] == "SUCCEEDED"

    with container.db.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL OR fence IS NOT NULL"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE fence IS NOT NULL"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM audit_log WHERE kind = 'startup_recovery'"
        ).fetchone()[0] >= 1
    assert summary["staging_removed"] >= len(RUNNING_STATES)
    assert list(container.objects.staging_dir.iterdir()) == []

    assert known["id"]
    assert not orphan.path.exists()
    assert (container.objects.quarantine_dir / orphan.key).exists()
    assert summary["orphans"]["quarantined"] == 1
    kept_key = container.assets.content(operator, known["id"]).path
    assert kept_key.exists()


async def test_queued_jobs_resume_after_recovery(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "resume"},
        },
        "resume-key-0001",
    )
    container.jobs.recover_after_restart()
    assert container.jobs.public(job["id"])["state"] == "QUEUED"
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    assert container.jobs.public(job["id"])["state"] == "SUCCEEDED"
    await container.dispatcher.close()


def test_recovery_clears_incomplete_staging_and_releases_slots(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    fence = str(uuid.uuid4())
    job = seed_job(
        container, state="RUNNING", fence=fence, slot_id="cpu:0"
    )
    container.objects.new_staging(fence)
    summary = container.jobs.recover_after_restart()
    assert summary["interrupted"] == 1
    assert summary["slots_released"] == 1
    assert container.jobs.public(job)["state"] == "INTERRUPTED"
    with container.db.connect() as connection:
        assert connection.execute(
            "SELECT job_id FROM slots WHERE slot_id = 'cpu:0'"
        ).fetchone()[0] is None
