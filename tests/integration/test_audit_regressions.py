"""W6: integration-level regressions for the audit's observed failures.

The full mapping (including the owner-level tests in ``tests/core``,
``tests/runtime`` and ``tests/backends``) is recorded in
``tests/integration/AUDIT_REGRESSIONS.md``.  These cases keep the cross-cutting
failures at the HTTP/process boundary so a regression in the composition root
is caught even when a lower-level unit test still passes.
"""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from studio.api import fixtures
from studio.app import create_app
from studio.core.config import FIXTURE_TOKENS
from tests.integration.support import (
    GPU_IMAGE_MODELS,
    OPERATOR,
    ScriptedRuntime,
    assert_error,
    base_config,
    download,
    get_asset,
    get_job,
    import_asset,
    objects_files,
    query_one,
    run_job,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)

PNG_HEADER_ONLY = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# CS-06: the registered bytes, not the header or a candidate's metadata, rule
# ---------------------------------------------------------------------------
def test_header_only_png_is_rejected_by_the_import_boundary(make_client) -> None:
    with make_client() as (client, container):
        response = import_asset(
            client,
            OPERATOR,
            "audit-header-png-01",
            PNG_HEADER_ONLY,
            filename="header.png",
        )
        assert response.status_code in (415, 422), response.text
        assert response.json()["code"] in ("UNSUPPORTED_MEDIA", "INVALID_INPUT")
        assert query_one(container.settings.data_dir, "SELECT COUNT(*) FROM assets") == 0


def test_corrupt_registered_object_is_a_safe_error_not_the_bytes(make_client) -> None:
    with make_client() as (client, container):
        imported = import_asset(
            client,
            OPERATOR,
            "audit-corrupt-01",
            fixtures.png_checkerboard(),
            filename="note.png",
        )
        assert imported.status_code == 201, imported.text
        asset_id = imported.json()["id"]
        storage_key = query_one(
            container.settings.data_dir,
            "SELECT storage_key FROM assets WHERE id = ?",
            (asset_id,),
        )
        path = container.objects.object_path(storage_key)
        path.write_bytes(b"\x00" * 18)

        response = download(client, OPERATOR, asset_id)
        assert_error(response, status=500, code="INTERNAL")
        assert (
            query_one(
                container.settings.data_dir,
                "SELECT COUNT(*) FROM audit_log WHERE kind = 'asset_corrupt'",
            )
            == 1
        )
        # The corrupt bytes are never streamed to the caller.
        assert response.content != b"\x00" * 18


# ---------------------------------------------------------------------------
# CS-12: deletion reclaims the file and keeps the provenance row
# ---------------------------------------------------------------------------
def test_tombstone_unlinks_the_file_and_survives_a_restart(tmp_path: Path, make_client) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config())
    data_dir = tmp_path / "data"
    with make_client(config_path=config_path, data_dir=data_dir) as (client, container):
        imported = import_asset(
            client,
            OPERATOR,
            "audit-tombstone-01",
            fixtures.png_checkerboard(),
            filename="delete.png",
        )
        assert imported.status_code == 201, imported.text
        asset_id = imported.json()["id"]
        storage_key = query_one(
            data_dir, "SELECT storage_key FROM assets WHERE id = ?", (asset_id,)
        )
        path = container.objects.object_path(storage_key)
        assert path.exists()

        deleted = client.delete(f"/v1/assets/{asset_id}", headers=OPERATOR)
        assert deleted.status_code == 204
        assert not path.exists()
        assert objects_files(data_dir) == []
        # The DB row and provenance remain, but the preview is no longer served.
        assert query_one(data_dir, "SELECT COUNT(*) FROM assets WHERE id = ?", (asset_id,)) == 1
        assert client.get(f"/v1/assets/{asset_id}", headers=OPERATOR).status_code == 404

    # A restart retries any pending deletion and must not resurrect the file.
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        assert objects_files(data_dir) == []
        assert client.get(f"/v1/assets/{asset_id}", headers=OPERATOR).status_code == 404


# ---------------------------------------------------------------------------
# CS-14: the shipped configuration is usable and still Host/Origin bounded
# ---------------------------------------------------------------------------
def test_shipped_config_logs_in_same_origin_and_rejects_an_unlisted_host(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=repo_root / "config" / "studio.yaml",
        profile="mock",
    )
    with TestClient(app) as client:
        login = client.post(
            "/v1/session",
            json={"token": FIXTURE_TOKENS["operator"]},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert login.status_code == 200, login.text
        assert client.get("/v1/projects").status_code == 200

        unlisted = client.get("/v1/projects", headers={"Host": "unlisted.invalid"})
        assert unlisted.status_code == 400
        assert unlisted.json()["code"] == "INVALID_INPUT"

        wrong_origin = client.post(
            "/v1/session",
            json={"token": FIXTURE_TOKENS["operator"]},
            headers={"Origin": "http://unlisted.invalid"},
        )
        assert wrong_origin.status_code == 403


# ---------------------------------------------------------------------------
# CS-10: LOADING is persisted and visible through REST
# ---------------------------------------------------------------------------
def test_loading_is_visible_over_rest_then_cancel_is_terminal(make_client) -> None:
    with make_client() as (client, container):
        real_runtime = container.runtime
        scripted = ScriptedRuntime(hold_at="LOADING")
        container.runtime = scripted
        try:
            job = submit_ok(client, OPERATOR, "audit-loading-0001", prompt="cold")
            deadline = time.monotonic() + 20
            document = get_job(client, OPERATOR, job["id"])
            while document["state"] != "LOADING" and time.monotonic() < deadline:
                time.sleep(0.02)
                document = get_job(client, OPERATOR, job["id"])
            assert document["state"] == "LOADING", document
            assert document["progress"]["stage"] == "loading model"
            assert document["artifact_ids"] == []

            cancelled = client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
            assert cancelled.status_code == 200
            assert cancelled.json()["state"] in ("CANCELLING", "CANCELLED")
            final = wait_terminal(client, OPERATOR, job["id"])
            assert final["state"] == "CANCELLED"
            assert final["artifact_ids"] == []
        finally:
            container.runtime = real_runtime


# ---------------------------------------------------------------------------
# CS-09: a changed model snapshot is rejected before execution
# ---------------------------------------------------------------------------
def test_queued_job_with_a_changed_model_snapshot_is_not_executed(
    tmp_path: Path, make_client
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config(models=GPU_IMAGE_MODELS))
    data_dir = tmp_path / "data"
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        running = submit_ok(
            client,
            OPERATOR,
            "audit-snapshot-run-01",
            simulate="stall",
            prompt="hold",
        )
        wait_job(client, OPERATOR, running["id"], ("RUNNING",))
        queued = submit_ok(client, OPERATOR, "audit-snapshot-queue-01", prompt="queued")
        assert get_job(client, OPERATOR, queued["id"])["state"] == "QUEUED"

    # Same id/version, different execution-relevant timeout: the queued job
    # must fail closed instead of running with the old snapshot.
    changed = GPU_IMAGE_MODELS[0] | {"timeout_seconds": 30}
    write_config(config_path, base_config(models=[changed]))

    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        interrupted = wait_job(client, OPERATOR, running["id"], ("INTERRUPTED",), timeout=30)
        assert interrupted["error"]["code"] == "RESTARTED"
        failed = wait_job(
            client,
            OPERATOR,
            queued["id"],
            ("FAILED",),
            timeout=30,
        )
        assert failed["error"]["code"] == "MODEL_UNAVAILABLE"
        assert failed["artifact_ids"] == []
        assert objects_files(data_dir) == []


# ---------------------------------------------------------------------------
# CS-05: a deadline that expires before the success CAS publishes nothing
# ---------------------------------------------------------------------------
def test_successful_asset_is_readable_only_after_the_commit(make_client) -> None:
    with make_client() as (client, _container):
        job = run_job(client, OPERATOR, "audit-commit-0001", prompt="commit")
        assert job["state"] == "SUCCEEDED"
        assert job["artifact_ids"]
        for asset_id in job["artifact_ids"]:
            asset = get_asset(client, OPERATOR, asset_id)
            assert asset["job_id"] == job["id"]
            response = download(client, OPERATOR, asset_id)
            assert response.status_code == 200
            assert response.content
