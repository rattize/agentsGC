"""Failure injection, races and restart recovery boundaries (A05/A06/A09/A10/A12)."""

from __future__ import annotations

import asyncio
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from studio.api import fixtures
from tests.integration.support import (
    AGENT,
    OPERATOR,
    assert_error,
    base_config,
    download,
    get_asset,
    get_job,
    import_asset,
    objects_files,
    query_one,
    run_job,
    submit,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)


def _post_job(client, key: str, prompt: str, *, headers=None):
    return client.post(
        "/v1/jobs",
        headers={**(headers or OPERATOR), "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": prompt, "seed": 1},
        },
    )


# ---------------------------------------------------------------------------
# Kill between artifact placement and the DB success commit
# ---------------------------------------------------------------------------
def test_crash_between_placement_and_commit_leaves_no_partial_publication(
    tmp_path: Path, make_client
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config())
    data_dir = tmp_path / "data"
    crash_seen = threading.Event()

    with make_client(config_path=config_path, data_dir=data_dir) as (client, container):
        async def crash_before_commit(_job_id: str, _fence: str) -> None:
            crash_seen.set()
            # BaseException in 3.12: the dispatcher cannot convert this into a
            # normal FAILED terminal state.  It models a process that dies
            # after the files were placed but before the success CAS.
            raise asyncio.CancelledError()

        container.dispatcher._before_commit = crash_before_commit
        job = submit_ok(client, OPERATOR, "crash-key-0001", prompt="crash")
        assert crash_seen.wait(10), "the commit barrier was never reached"
        # The job is still POST_PROCESSING and no asset rows were committed.
        document = get_job(client, OPERATOR, job["id"])
        assert document["state"] == "POST_PROCESSING"
        assert document["artifact_ids"] == []
        with container.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM assets WHERE job_id = ?", (job["id"],)
            ).fetchone()[0] == 0
        placed = objects_files(data_dir)
        assert placed, "the injected crash must happen after files were placed"

    with make_client(config_path=config_path, data_dir=data_dir) as (client, container):
        recovered = wait_job(client, OPERATOR, job["id"], ("INTERRUPTED",), timeout=20)
        assert recovered["error"]["code"] == "RESTARTED"
        assert recovered["artifact_ids"] == []
        with container.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM assets WHERE job_id = ?", (job["id"],)
            ).fetchone()[0] == 0
        # Every unregistered object was quarantined, never published.
        assert objects_files(data_dir) == []
        assert any((data_dir / "quarantine").iterdir())

        after = run_job(client, OPERATOR, "crash-key-0002", prompt="after")
        assert after["state"] == "SUCCEEDED"
        assert download(client, OPERATOR, after["artifact_ids"][0]).status_code == 200


# ---------------------------------------------------------------------------
# Double submit race
# ---------------------------------------------------------------------------
def _race_submit(client, payloads: list[tuple[str, str]]) -> list:
    barrier = threading.Barrier(len(payloads))

    def call(key: str, prompt: str):
        barrier.wait()
        return _post_job(client, key, prompt)

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        futures = [pool.submit(call, key, prompt) for key, prompt in payloads]
        return [future.result(timeout=20) for future in futures]


def test_double_submit_race_creates_one_job(make_client) -> None:
    with make_client() as (client, container):
        responses = _race_submit(
            client,
            [("race-key-00001", "same"), ("race-key-00001", "same")],
        )
        assert [response.status_code for response in responses] == [202, 202]
        ids = {response.json()["id"] for response in responses}
        assert len(ids) == 1
        job_id = ids.pop()
        with container.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_double_submit_race_with_different_content_has_one_winner(make_client) -> None:
    with make_client() as (client, container):
        responses = _race_submit(
            client,
            [("race-key-00002", "one"), ("race-key-00002", "two")],
        )
        assert sorted(response.status_code for response in responses) == [202, 409]
        conflict = next(response for response in responses if response.status_code == 409)
        assert_error(conflict, status=409, code="IDEMPOTENCY_CONFLICT")
        with container.db.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Concurrent cancel and success
# ---------------------------------------------------------------------------
def test_cancel_wins_at_the_success_cas(make_client) -> None:
    with make_client() as (client, container):
        principal = container.settings.principal("operator")

        async def cancel_at_commit(job_id: str, _fence: str) -> None:
            # Run the cancel on a worker thread while the event loop awaits it:
            # this is a genuine concurrent write against the success CAS.
            await asyncio.to_thread(container.jobs.request_cancel, principal, job_id)

        container.dispatcher._before_commit = cancel_at_commit
        job = submit_ok(client, OPERATOR, "race-cancel-0001", prompt="race")
        final = wait_terminal(client, OPERATOR, job["id"])
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
        assert final["error"] is None
        assert container.assets.artifacts_for_job(job["id"]) == []
        assert objects_files(container.settings.data_dir) == []


def test_concurrent_cancel_and_success_leave_one_consistent_terminal_state(
    make_client,
) -> None:
    with make_client() as (client, container):
        principal = container.settings.principal("operator")
        for index in range(5):
            job = submit_ok(client, OPERATOR, f"race-mixed-{index:04d}", prompt="mixed")
            thread = threading.Thread(
                target=lambda job_id=job["id"]: container.jobs.request_cancel(
                    principal, job_id
                )
            )
            thread.start()
            final = wait_terminal(client, OPERATOR, job["id"], timeout=20)
            thread.join(timeout=20)
            assert final["state"] in ("SUCCEEDED", "CANCELLED")
            assets = container.assets.artifacts_for_job(job["id"])
            if final["state"] == "CANCELLED":
                assert final["artifact_ids"] == []
                assert assets == []
            else:
                assert final["artifact_ids"]
                published = {
                    asset["id"] for asset in assets if asset["role"] != "preview"
                }
                assert published == set(final["artifact_ids"])
                for asset_id in final["artifact_ids"]:
                    assert download(client, OPERATOR, asset_id).status_code == 200


# ---------------------------------------------------------------------------
# Disk full / oversized upload do not mutate other assets
# ---------------------------------------------------------------------------
def test_disk_full_and_oversized_upload_leave_existing_assets_intact(
    make_client, monkeypatch
) -> None:
    config = base_config(limits={"upload_bytes": 512})
    with make_client(config=config) as (client, _container):
        valid = import_asset(
            client, OPERATOR, "failure-disk-01", fixtures.png_checkerboard(),
            filename="valid.png",
        ).json()
        original = download(client, OPERATOR, valid["id"]).content

        oversized = import_asset(
            client, OPERATOR, "failure-disk-02", b"x" * 1024, filename="big.bin"
        )
        assert_error(oversized, status=413, code="TOO_LARGE")

        monkeypatch.setattr("studio.storage.objects.free_bytes", lambda _path: 0)
        full = import_asset(
            client, OPERATOR, "failure-disk-03", fixtures.png_checkerboard(),
            filename="full.png",
        )
        assert_error(full, status=503, code="DISK_FULL")

        assert get_asset(client, OPERATOR, valid["id"])["sha256"] == valid["sha256"]
        assert download(client, OPERATOR, valid["id"]).content == original


# ---------------------------------------------------------------------------
# A09: a DB-registered asset whose file disappeared is a failure, not a 404
# ---------------------------------------------------------------------------
def test_missing_object_content_is_reported_and_audited(make_client) -> None:
    with make_client() as (client, container):
        job = run_job(client, OPERATOR, "missing-key-0001", prompt="missing")
        asset_id = job["artifact_ids"][0]
        storage_key = query_one(
            container.settings.data_dir,
            "SELECT storage_key FROM assets WHERE id = ?",
            (asset_id,),
        )
        path = container.objects.object_path(storage_key)
        path.unlink()
        response = download(client, OPERATOR, asset_id)
        assert_error(response, status=500, code="INTERNAL")
        assert query_one(
            container.settings.data_dir,
            "SELECT COUNT(*) FROM audit_log WHERE kind = 'asset_missing'",
        ) == 1


# ---------------------------------------------------------------------------
# Known idempotency ordering issue (inherited from the Core hand-off)
# ---------------------------------------------------------------------------
@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known Core issue: JobRepository.submit validates the model before the "
        "idempotency row, so replaying an accepted key after the model was "
        "disabled/removed returns 404/503 instead of the original job."
    ),
)
def test_known_idempotency_replay_after_model_removal(
    tmp_path: Path, make_client
) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config())
    data_dir = tmp_path / "data"
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        job = submit_ok(client, OPERATOR, "known-idem-0001", prompt="original")

    write_config(
        config_path,
        base_config(backend_enabled=False),
    )
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        replay = submit(client, OPERATOR, "known-idem-0001", prompt="original")
        assert replay.status_code == 202
        assert replay.json()["id"] == job["id"]


# ---------------------------------------------------------------------------
# HTTP error matrix used for MCP/HTTP parity
# ---------------------------------------------------------------------------
def test_http_error_envelope_matrix(make_client) -> None:
    with make_client() as (client, container):
        assert_error(client.get("/v1/projects"), status=401, code="UNAUTHENTICATED")
        assert_error(
            client.delete(f"/v1/assets/{uuid.uuid4()}", headers=AGENT),
            status=403,
            code="FORBIDDEN",
        )
        assert_error(
            client.get(f"/v1/jobs/{uuid.uuid4()}", headers=OPERATOR),
            status=404,
            code="NOT_FOUND",
        )
        first = submit_ok(client, OPERATOR, "error-key-0001", prompt="one")
        assert_error(
            submit(client, OPERATOR, "error-key-0001", prompt="two"),
            status=409,
            code="IDEMPOTENCY_CONFLICT",
        )
        missing = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "error-key-0002"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"seed": 1},
            },
        )
        assert_error(missing, status=422, code="INVALID_INPUT")
        assert first["id"]

    limited_config = base_config(limits={"generate_per_minute": 1})
    with make_client(config=limited_config) as (client, _container):
        submit_ok(client, OPERATOR, "error-key-0003")
        assert_error(
            submit(client, OPERATOR, "error-key-0004"),
            status=429,
            code="RATE_LIMITED",
        )

    inactive = base_config()
    inactive["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:9",
    }
    with make_client(config=inactive) as (client, _container):
        assert_error(
            submit(client, OPERATOR, "error-key-0005", model="stable-audio"),
            status=503,
            code="MODEL_UNAVAILABLE",
        )
