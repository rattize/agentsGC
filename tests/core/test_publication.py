"""R07: preview-only results are rejected before publication.

The adapter contract requires at least one published ``source``/``derived``
artifact; a preview is only an attachment.  These regressions drive the REST
surface and assert both the terminal Job document and the absence of any
published asset row or object file.
"""

from __future__ import annotations

import asyncio

from studio.api import fixtures
from studio.contracts.runtime import ArtifactCandidate
from tests.core.conftest import assert_schema
from tests.core.fakes import FakeAdapter, FakeRuntime, core_app

OPERATOR = {"Authorization": "Bearer fixture-operator-token-0000000000000001"}
MODEL = {"id": "mock-image", "version": "1"}


def _submit(client, key: str):
    return client.post(
        "/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": MODEL,
            "parameters": {"prompt": "publication"},
        },
    )


def _drive(container) -> None:
    async def run() -> None:
        await container.dispatcher.tick()
        await container.dispatcher.drain()

    asyncio.run(run())


def _get(client, job_id: str) -> dict:
    response = client.get(f"/v1/jobs/{job_id}", headers=OPERATOR)
    assert response.status_code == 200, response.text
    return response.json()


def _object_files(container) -> list:
    return [path for path in container.objects.objects_dir.rglob("*") if path.is_file()]


class PreviewOnlyRuntime(FakeRuntime):
    """A runtime that returns one valid PNG as a preview and nothing else."""

    def _write_artifacts(self, plan, kind):
        plan.staging.mkdir(parents=True, exist_ok=True)
        (plan.staging / "only.png").write_bytes(fixtures.png_checkerboard())
        return (
            ArtifactCandidate(
                relative_path="only.png",
                role="preview",
                format="png",
                media_type="image/png",
                preview_kind="image",
                parent_paths=(),
                metadata={"width": 8, "height": 8},
            ),
        )


class UnknownPreviewParentRuntime(FakeRuntime):
    """A mixed result whose preview points at a path that does not exist."""

    def _write_artifacts(self, plan, kind):
        plan.staging.mkdir(parents=True, exist_ok=True)
        (plan.staging / "out.png").write_bytes(fixtures.png_checkerboard())
        (plan.staging / "thumb.png").write_bytes(
            fixtures.png_checkerboard(width=16, height=4, cell=1)
        )
        return (
            ArtifactCandidate(
                relative_path="out.png",
                role="source",
                format="png",
                media_type="image/png",
                preview_kind=None,
                parent_paths=(),
                metadata={"width": 8, "height": 8},
            ),
            ArtifactCandidate(
                relative_path="thumb.png",
                role="preview",
                format="png",
                media_type="image/png",
                preview_kind="image",
                parent_paths=("missing.png",),
                metadata={"width": 16, "height": 4},
            ),
        )


def test_preview_only_result_is_artifact_invalid_without_publication(tmp_path) -> None:
    runtime = PreviewOnlyRuntime()
    with core_app(tmp_path, runtime=runtime) as (client, container):
        accepted = _submit(client, "preview-only-01")
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]

        _drive(container)
        document = _get(client, job_id)

        assert_schema("Job", document)
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "ARTIFACT_INVALID"
        assert document["artifact_ids"] == []
        assert container.assets.artifacts_for_job(job_id) == []
        assert _object_files(container) == []
        with container.db.connect() as connection:
            assert (
                connection.execute(
                    "SELECT COUNT(*) FROM assets WHERE job_id = ?", (job_id,)
                ).fetchone()[0]
                == 0
            )
            assert connection.execute(
                "SELECT job_id FROM slots WHERE job_id IS NOT NULL"
            ).fetchall() == []


def test_preview_with_unknown_parent_is_artifact_invalid(tmp_path) -> None:
    runtime = UnknownPreviewParentRuntime()
    with core_app(tmp_path, runtime=runtime) as (client, container):
        accepted = _submit(client, "preview-parent-01")
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]

        _drive(container)
        document = _get(client, job_id)

        assert_schema("Job", document)
        assert document["state"] == "FAILED"
        assert document["error"]["code"] == "ARTIFACT_INVALID"
        assert document["artifact_ids"] == []
        assert container.assets.artifacts_for_job(job_id) == []
        assert _object_files(container) == []


def test_mixed_source_and_preview_result_publishes_a_valid_job(tmp_path) -> None:
    with core_app(tmp_path, runtime=FakeRuntime(), adapter=FakeAdapter()) as (
        client,
        container,
    ):
        accepted = _submit(client, "mixed-result-01")
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["id"]

        _drive(container)
        document = _get(client, job_id)

        # The shared contract requires at least one published artifact and no
        # error for SUCCEEDED; the preview itself is not an artifact_id.
        assert_schema("Job", document)
        assert document["state"] == "SUCCEEDED"
        assert document["error"] is None
        assert len(document["artifact_ids"]) == 1

        assets = container.assets.artifacts_for_job(job_id)
        assert [asset["role"] for asset in assets] == ["source", "preview"]
        preview = assets[1]
        assert preview["parent_asset_ids"] == [assets[0]["id"]]
        assert preview["id"] not in document["artifact_ids"]
        assert _object_files(container)
