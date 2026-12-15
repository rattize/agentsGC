"""CS-16: input provenance, mock inheritance and explicit rejection."""

from __future__ import annotations

import asyncio
import json

import pytest

from studio.api import fixtures
from studio.api.errors import ApiError
from studio.contracts.runtime import ArtifactCandidate
from tests.core.fakes import FakeAdapter, FakeClock, FakeRuntime, build_container

MODEL = {"id": "mock-image", "version": "1"}


async def _run(container) -> None:
    await container.dispatcher.tick()
    await container.dispatcher.drain()
    await container.dispatcher.close()


def _import(container, key: str, project_id: str = "demo") -> dict:
    principal = container.settings.principal("operator")
    return container.assets.import_asset(
        principal, project_id, "input.png", fixtures.png_checkerboard(), key
    )


def _submit(container, key: str, inputs=(), project_id: str = "demo") -> str:
    principal = container.settings.principal("operator")
    job = container.jobs.submit(
        principal,
        {
            "project_id": project_id,
            "model": MODEL,
            "parameters": {"prompt": "derive"},
            "input_asset_ids": list(inputs),
        },
        key,
    )
    return job["id"]


def _source(container, job_id: str) -> dict:
    assets = container.assets.artifacts_for_job(job_id)
    return next(asset for asset in assets if asset["role"] == "source")


def test_generated_assets_link_to_job_inputs(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    first = _import(container, "prov-import-01")
    second = _import(container, "prov-import-02")
    job = _submit(container, "prov-submit-01", [first["id"], second["id"]])
    asyncio.run(_run(container))
    source = _source(container, job)
    assert set(source["parent_asset_ids"]) == {first["id"], second["id"]}


def test_mock_input_is_inherited_by_a_non_mock_model(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=FakeAdapter(mock=False),
        clock=FakeClock(),
    )
    imported = _import(container, "prov-mock-01")
    with container.db.transaction() as connection:
        connection.execute("UPDATE assets SET mock = 1 WHERE id = ?", (imported["id"],))
    job = _submit(container, "prov-mock-02", [imported["id"]])
    asyncio.run(_run(container))
    source = _source(container, job)
    assert source["mock"] is True
    assert imported["id"] in source["parent_asset_ids"]


def test_non_mock_input_does_not_mark_the_output_mock(tmp_path) -> None:
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=FakeAdapter(mock=False),
        clock=FakeClock(),
    )
    imported = _import(container, "prov-real-01")
    job = _submit(container, "prov-real-02", [imported["id"]])
    asyncio.run(_run(container))
    source = _source(container, job)
    assert source["mock"] is False


def test_cross_project_input_is_rejected(tmp_path) -> None:
    config = {
        "projects": [
            {"id": "demo", "name": "Demo"},
            {"id": "lab", "name": "Lab"},
        ]
    }
    container = build_container(
        tmp_path,
        runtime=FakeRuntime(),
        adapter=FakeAdapter(),
        clock=FakeClock(),
        config=config,
    )
    imported = _import(container, "prov-cross-01")
    with pytest.raises(ApiError) as excinfo:
        _submit(container, "prov-cross-02", [imported["id"]], project_id="lab")
    assert excinfo.value.status == 404


def test_parent_link_survives_parent_tombstone(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    imported = _import(container, "prov-delete-01")
    job = _submit(container, "prov-delete-02", [imported["id"]])
    asyncio.run(_run(container))
    source = _source(container, job)
    principal = container.settings.principal("operator")
    container.assets.delete(principal, imported["id"])
    after = container.assets.get(principal, source["id"])
    assert imported["id"] in after["parent_asset_ids"]


def test_worker_receives_private_read_only_input_copies(tmp_path) -> None:
    seen: dict[str, object] = {}

    class RecordingRuntime(FakeRuntime):
        async def execute(self, plan, emit):
            seen["inputs"] = {
                str(asset_id): (path, path.stat().st_mode & 0o777, path.read_bytes())
                for asset_id, path in plan.inputs.items()
            }
            seen["staging"] = plan.staging
            return await super().execute(plan, emit)

    container = build_container(
        tmp_path,
        runtime=RecordingRuntime(),
        adapter=FakeAdapter(),
        clock=FakeClock(),
    )
    imported = _import(container, "prov-private-01")
    _submit(container, "prov-private-02", [imported["id"]])
    asyncio.run(_run(container))

    inputs = seen["inputs"]
    staging = seen["staging"]
    assert inputs
    for path, mode, content in inputs.values():
        assert path.parent == staging / "inputs"
        assert mode == 0o400
        assert content == fixtures.png_checkerboard()


def test_tombstoned_object_is_reclaimed_after_a_crash(tmp_path) -> None:
    container = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    imported = _import(container, "prov-crash-01")
    with container.db.connect() as connection:
        key = connection.execute(
            "SELECT storage_key FROM assets WHERE id = ?", (imported["id"],)
        ).fetchone()["storage_key"]
    path = container.objects.object_path(key)
    # Simulate a crash between the durable tombstone and the unlink.
    with container.db.transaction() as connection:
        connection.execute(
            "UPDATE assets SET tombstone_at = '2026-01-01T00:00:00.000Z' WHERE id = ?",
            (imported["id"],),
        )
    assert path.exists()
    container.close()

    restarted = build_container(
        tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter(), clock=FakeClock()
    )
    try:
        assert not path.exists()
    finally:
        restarted.close()


def test_unknown_parent_path_is_recorded(tmp_path) -> None:
    class UnknownParentRuntime(FakeRuntime):
        def _write_artifacts(self, plan, kind):
            plan.staging.mkdir(parents=True, exist_ok=True)
            (plan.staging / "out.png").write_bytes(fixtures.png_checkerboard())
            return (
                ArtifactCandidate(
                    relative_path="out.png",
                    role="source",
                    format="png",
                    media_type="image/png",
                    preview_kind=None,
                    parent_paths=("missing.png",),
                    metadata={},
                ),
            )

    container = build_container(
        tmp_path,
        runtime=UnknownParentRuntime(),
        adapter=FakeAdapter(),
        clock=FakeClock(),
    )
    job = _submit(container, "prov-unknown-01")
    asyncio.run(_run(container))
    source = _source(container, job)
    assert source["parent_asset_ids"] == []
    with container.db.connect() as connection:
        rows = connection.execute(
            "SELECT detail_json FROM audit_log WHERE kind = 'provenance_ignored'"
        ).fetchall()
    details = [json.loads(row["detail_json"]) for row in rows]
    unknown = [item for item in details if item.get("reason") == "unknown_parent_path"]
    assert unknown
    # R10: the adapter-provided path is never retained in the audit detail.
    assert all("parent_path" not in item for item in details)
    assert all("missing.png" not in json.dumps(item) for item in details)
    assert unknown[0]["role"] == "source"
    assert isinstance(unknown[0]["ordinal"], int)
