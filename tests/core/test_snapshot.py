"""CS-09: a queued job runs only against its frozen execution snapshot."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from studio.core.clock import FakeClock, format_timestamp
from studio.core.db import Database
from studio.core.registry import ModelDefinition
from tests.core.fakes import (
    FakeAdapter,
    FakeRuntime,
    build_container,
    model_document,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = {
    "project_id": "demo",
    "model": {"id": "mock-image", "version": "1"},
    "parameters": {"prompt": "snapshot"},
}


class ConfigAdapter(FakeAdapter):
    """Fake adapter whose advertised model definition can change."""

    def __init__(
        self,
        *,
        timeout: int = 60,
        availability: str = "ready",
        models: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__(lane="cpu", models=models)
        self.timeout = timeout
        self.availability = availability

    def describe(self):
        documents = []
        for raw in super().describe():
            document = dict(raw)
            document["resources"] = dict(document["resources"])
            document["resources"]["timeout_seconds"] = self.timeout
            document["availability"] = self.availability
            document["installation"] = (
                "installed" if self.availability == "ready" else "missing"
            )
            documents.append(document)
        return tuple(documents)


def _submit(container, key: str = "snapshot-key-01") -> str:
    principal = container.settings.principal("operator")
    return container.jobs.submit(principal, PAYLOAD, key)["id"]


def _build(root: Path, *, adapter=None, runtime=None, config=None):
    return build_container(
        root,
        adapter=adapter or ConfigAdapter(),
        runtime=runtime or FakeRuntime(),
        clock=FakeClock(),
        config=config,
    )


def _seed_legacy_job(legacy: Database, model: ModelDefinition, *, job_id: str) -> None:
    """Insert a pre-0003 queued row: frozen model, digest, NULL snapshot."""
    now = format_timestamp(FakeClock().now())
    with legacy.transaction() as connection:
        connection.execute(
            "INSERT INTO projects(id, name, active) VALUES ('demo', 'Demo', 1)"
        )
        connection.execute(
            "INSERT INTO principals(id, role, scopes_json, active)"
            " VALUES ('operator', 'operator', '[]', 1)"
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
                model.digest(),
                json.dumps(model.to_public(), sort_keys=True),
                json.dumps({"stage": "queued", "percent": None}),
                json.dumps({"prompt": "legacy"}),
                json.dumps({"prompt": "legacy"}),
                now,
                now,
            ),
        )


async def _claim_and_run(container, runtime: FakeRuntime) -> None:
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    await container.dispatcher.close()


async def test_changed_timeout_for_same_version_is_not_run(tmp_path) -> None:
    first = _build(tmp_path)
    job = _submit(first)
    first.close()

    runtime = FakeRuntime()
    second = _build(tmp_path, adapter=ConfigAdapter(timeout=30), runtime=runtime)
    await _claim_and_run(second, runtime)
    document = second.jobs.public(job)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "MODEL_UNAVAILABLE"
    assert runtime.executions == []
    assert runtime.admit_calls == []


async def test_disabled_model_is_not_run(tmp_path) -> None:
    first = _build(tmp_path)
    job = _submit(first)
    first.close()

    runtime = FakeRuntime()
    second = _build(tmp_path, adapter=ConfigAdapter(availability="disabled"), runtime=runtime)
    await _claim_and_run(second, runtime)
    assert second.jobs.public(job)["error"]["code"] == "MODEL_UNAVAILABLE"
    assert runtime.executions == []


async def test_removed_model_is_not_run(tmp_path) -> None:
    first = _build(tmp_path)
    job = _submit(first)
    first.close()

    runtime = FakeRuntime()
    second = _build(tmp_path, adapter=ConfigAdapter(models=("mock-audio",)), runtime=runtime)
    await _claim_and_run(second, runtime)
    assert second.jobs.public(job)["error"]["code"] == "MODEL_UNAVAILABLE"
    assert runtime.executions == []


async def test_backend_setting_change_is_not_run(tmp_path) -> None:
    first = _build(tmp_path)
    job = _submit(first)
    first.close()

    runtime = FakeRuntime()
    second = _build(
        tmp_path,
        runtime=runtime,
        config={"backends": {"mock": {"type": "mock", "models": ["mock-image"]}}},
    )
    await _claim_and_run(second, runtime)
    assert second.jobs.public(job)["error"]["code"] == "MODEL_UNAVAILABLE"
    assert runtime.executions == []


async def test_unrelated_configuration_change_still_runs(tmp_path) -> None:
    first = _build(tmp_path)
    job = _submit(first)
    first.close()

    runtime = FakeRuntime()
    second = _build(
        tmp_path,
        runtime=runtime,
        config={"limits": {"generate_per_minute": 7}},
    )
    await _claim_and_run(second, runtime)
    document = second.jobs.public(job)
    assert document["state"] == "SUCCEEDED"
    assert runtime.executions == [job]


class ObservedSchemaAdapter(FakeAdapter):
    """A healthy adapter whose observed service limit changes at runtime."""

    def __init__(self, maximum: int = 30) -> None:
        super().__init__(lane="cpu")
        self.maximum = maximum

    def describe(self):
        documents = []
        for raw in super().describe():
            document = dict(raw)
            schema = json.loads(json.dumps(document["input_schema"]))
            schema["properties"]["seed"]["maximum"] = self.maximum
            document["input_schema"] = schema
            documents.append(document)
        return tuple(documents)


async def test_observed_schema_refresh_does_not_invalidate_a_queued_job(tmp_path) -> None:
    adapter = ObservedSchemaAdapter(maximum=30)
    runtime = FakeRuntime()
    container = _build(tmp_path, adapter=adapter, runtime=runtime)
    await container.refresh_availability()
    model = container.registry.get("mock-image", "1")
    digest = model.digest()
    job = _submit(container, "observed-schema-01")
    with container.db.connect() as connection:
        fingerprint = connection.execute(
            "SELECT snapshot_fingerprint FROM jobs WHERE id = ?", (job,)
        ).fetchone()[0]

    # The service reports a smaller limit; health stays ok.
    adapter.maximum = 3
    await container.refresh_availability()

    refreshed = container.registry.get("mock-image", "1")
    assert refreshed.input_schema["properties"]["seed"]["maximum"] == 3
    assert refreshed.digest() == digest
    with container.db.connect() as connection:
        stored = connection.execute(
            "SELECT snapshot_fingerprint FROM jobs WHERE id = ?", (job,)
        ).fetchone()[0]
    assert stored == fingerprint

    await _claim_and_run(container, runtime)
    assert container.jobs.public(job)["state"] == "SUCCEEDED"
    assert runtime.executions == [job]


async def test_replay_after_config_change_returns_the_original_job(tmp_path) -> None:
    first = _build(tmp_path)
    original = _submit(first, "snapshot-replay-01")
    first.close()

    second = _build(tmp_path, adapter=ConfigAdapter(timeout=30))
    principal = second.settings.principal("operator")
    replay = second.jobs.submit(principal, PAYLOAD, "snapshot-replay-01")
    assert replay["id"] == original
    assert second.jobs.public(original)["state"] == "QUEUED"


async def test_legacy_database_migrates_and_backfills_the_snapshot(tmp_path) -> None:
    root = tmp_path / "legacy"
    data = root / "data"
    data.mkdir(parents=True)
    old_migrations = root / "old-migrations"
    old_migrations.mkdir()
    for name in ("0001_init.sql", "0002_session_credential.sql"):
        shutil.copy(REPO_ROOT / "migrations" / name, old_migrations / name)

    legacy = Database(data / "studio.db", migrations_dir=old_migrations)
    assert legacy.initialize() == 2

    model = ModelDefinition(
        document=model_document(
            "mock-image", "image", ["png"], lane="cpu", timeout_seconds=60
        )
    )
    job_id = "00000000-0000-4000-8000-000000000001"
    _seed_legacy_job(legacy, model, job_id=job_id)

    runtime = FakeRuntime()
    container = _build(root, runtime=runtime)
    assert container.db.schema_version() == 3
    await _claim_and_run(container, runtime)
    document = container.jobs.public(job_id)
    assert document["state"] == "SUCCEEDED"
    assert runtime.executions == [job_id]
    with container.db.connect() as connection:
        row = connection.execute(
            "SELECT execution_snapshot_json, snapshot_fingerprint FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    assert row["snapshot_fingerprint"]
    assert json.loads(row["execution_snapshot_json"])["model_digest"] == model.digest()


async def test_legacy_row_with_a_changed_definition_fails_closed(tmp_path) -> None:
    """R09: a NULL fingerprint must not bypass the stored model digest."""
    root = tmp_path / "legacy"
    data = root / "data"
    data.mkdir(parents=True)
    old_migrations = root / "old-migrations"
    old_migrations.mkdir()
    for name in ("0001_init.sql", "0002_session_credential.sql"):
        shutil.copy(REPO_ROOT / "migrations" / name, old_migrations / name)

    legacy = Database(data / "studio.db", migrations_dir=old_migrations)
    assert legacy.initialize() == 2

    # The row was accepted against a 30s definition; the current adapter
    # advertises the default 60s, so the stored digest no longer matches.
    accepted = ModelDefinition(
        document=model_document(
            "mock-image", "image", ["png"], lane="cpu", timeout_seconds=30
        )
    )
    job_id = "00000000-0000-4000-8000-000000000002"
    _seed_legacy_job(legacy, accepted, job_id=job_id)

    runtime = FakeRuntime()
    container = _build(root, runtime=runtime)
    assert container.db.schema_version() == 3
    await _claim_and_run(container, runtime)

    document = container.jobs.public(job_id)
    assert document["state"] == "FAILED"
    assert document["error"]["code"] == "MODEL_UNAVAILABLE"
    assert document["artifact_ids"] == []
    assert runtime.executions == []
    assert runtime.admit_calls == []
    with container.db.connect() as connection:
        row = connection.execute(
            "SELECT execution_snapshot_json, snapshot_fingerprint FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    # No backfill happened for an unprovable legacy row.
    assert row["snapshot_fingerprint"] is None
    assert row["execution_snapshot_json"] is None
