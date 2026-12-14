"""A09: artifact placement is all-or-nothing around the success CAS."""

from __future__ import annotations

import hashlib

from studio.core.dispatch import Dispatcher
from studio.storage import objects as objects_module
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}


def _submit(container, key: str) -> str:
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {"project_id": "demo", "model": MODEL, "parameters": {"prompt": key}},
        key,
    )
    return job["id"]


async def _run(container, dispatcher=None) -> None:
    dispatcher = dispatcher or container.dispatcher
    await dispatcher.tick()
    await dispatcher.drain()
    await dispatcher.close()


def _assert_clean(container, job_id: str, code: str) -> None:
    document = container.jobs.public(job_id)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == code
    assert document["artifact_ids"] == []
    assert container.assets.artifacts_for_job(job_id) == []
    with container.db.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM assets WHERE job_id = ?", (job_id,)
        ).fetchone()[0] == 0
    assert [p for p in container.objects.objects_dir.rglob("*") if p.is_file()] == []


async def test_failure_before_rename(tmp_path, monkeypatch) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "rename-key-01")

    def broken_replace(*args, **kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(objects_module.os, "replace", broken_replace)
    await _run(container)
    _assert_clean(container, job, "ARTIFACT_INVALID")


async def test_failure_after_rename_before_db_commit(tmp_path) -> None:
    class FailingDispatcher(Dispatcher):
        async def _before_commit(self, job_id: str, fence: str) -> None:
            raise RuntimeError("commit preparation failed")

    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "post-rename-key-01")
    await _run(container, FailingDispatcher(container))
    _assert_clean(container, job, "INTERNAL")


async def test_failure_inside_db_transaction(tmp_path, monkeypatch) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "db-key-000001")

    def broken_publish(connection, job_row, result, collected, now):
        connection.execute(
            "INSERT INTO assets(id, project_id, job_id, ordinal, model_id, model_version,"
            " model_revision, origin, mock, role, modality, prompt, seed,"
            " parameters_json, format, media_type, bytes, sha256, filename,"
            " storage_key, tombstone_at, created_at)"
            " VALUES ('00000000-0000-4000-8000-000000000001', 'demo', ?, 0, NULL,"
            " NULL, NULL, 'generated', 1, 'source', 'image', NULL, NULL, '{}', 'png',"
            " 'image/png', 1, ?, 'x.png', ?, NULL, ?)",
            (job_row["id"], "0" * 64, "00000000-0000-4000-8000-0000000000aa", now),
        )
        raise RuntimeError("transaction failure")

    monkeypatch.setattr(container.assets, "_publish_assets", broken_publish)
    await _run(container)
    _assert_clean(container, job, "INTERNAL")


async def test_non_success_state_never_exposes_artifacts(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "race-key-0001")
    await _run(container)
    assert container.jobs.public(job)["state"] == "SUCCEEDED"
    # A reader that sees the pre-commit state must not see committed assets.
    with container.db.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET state = 'POST_PROCESSING' WHERE id = ?", (job,)
        )
    document = container.jobs.public(job)
    assert document["state"] == "POST_PROCESSING"
    assert document["artifact_ids"] == []
    assert len(container.assets.artifacts_for_job(job)) == 2


async def test_success_publishes_consistent_metadata(tmp_path) -> None:
    runtime = FakeRuntime()
    container = build_container(
        tmp_path, runtime=runtime, adapter=FakeAdapter(), clock=FakeClock()
    )
    job = _submit(container, "success-key-01")
    await _run(container)
    document = container.jobs.public(job)
    assert document["state"] == "SUCCEEDED"
    assert document["error"] is None
    assert len(document["artifact_ids"]) == 1

    assets = container.assets.artifacts_for_job(job)
    assert [asset["role"] for asset in assets] == ["source", "preview"]
    source = assets[0]
    preview = assets[1]
    assert source["mock"] is True
    assert source["origin"] == "mock"
    assert source["model"] == MODEL
    assert preview["role"] == "preview"
    assert preview["parent_asset_ids"] == [source["id"]]
    assert preview["modality"] == "image"

    for asset in assets:
        info = container.assets.content(
            container.settings.principal("operator"), asset["id"]
        )
        data = info.path.read_bytes()
        assert len(data) == asset["bytes"]
        assert hashlib.sha256(data).hexdigest() == asset["sha256"]

    inspection = container.assets.inspection(
        container.settings.principal("operator"), source["id"]
    )
    assert inspection["previews"][0]["asset_id"] == preview["id"]
    assert inspection["previews"][0]["content_url"].endswith("/content")
    assert inspection["metadata"]["width"] == 8

    with container.db.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
        ).fetchone()[0] == 0
