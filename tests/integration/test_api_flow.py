"""A01–A06, A09–A12, A17: HTTP mock end-to-end against the real application.

The application is always the real composition root
(``studio.app.create_app``) with ``CREATION_PROFILE=mock``: real dispatcher,
real SQLite store, real mock adapters and the real Runtime in fake mode.  Only
the clock/barrier cases use a small scripted Runtime or the dispatcher's
documented commit seam.
"""

from __future__ import annotations

import json
import struct
import time
import uuid
from pathlib import Path

import pytest

from studio.api import fixtures
from studio.contracts.runtime import ArtifactCandidate
from studio.core.config import LimitsSettings, token_digest
from studio.storage.objects import ObjectStore, StorageError
from tests.integration.support import (
    AGENT,
    GPU_IMAGE_MODELS,
    OPERATOR,
    PUBLIC_WAIT_REASONS,
    ScriptedRuntime,
    assert_contract,
    assert_error,
    base_config,
    download,
    get_asset,
    get_job,
    import_asset,
    inspection,
    network_disabled,
    objects_files,
    parse_glb,
    parse_png,
    parse_voxel,
    parse_wav,
    query_one,
    run_job,
    seed_job_row,
    seed_object,
    seed_staging,
    sha256_hex,
    staging_dirs,
    submit,
    submit_ok,
    wait_job,
    wait_terminal,
    write_config,
)


def _container(client):
    return client.app.state.container


def _active_slots(container, lane: str) -> int:
    with container.db.connect() as connection:
        return int(
            connection.execute(
                "SELECT COUNT(*) FROM slots WHERE lane = ? AND job_id IS NOT NULL",
                (lane,),
            ).fetchone()[0]
        )


def _job_states(client, headers, ids: list[str]) -> dict[str, str]:
    return {job_id: get_job(client, headers, job_id)["state"] for job_id in ids}


# ---------------------------------------------------------------------------
# A01/A02 — authentication, authorisation, sharing and sessions
# ---------------------------------------------------------------------------
def test_auth_matrix(make_client) -> None:
    with make_client() as (client, _container):
        for path in (
            "/v1/projects",
            "/v1/models",
            "/v1/gpu",
            "/v1/jobs?project_id=demo",
            "/v1/assets?project_id=demo",
        ):
            response = client.get(path)
            assert_error(response, status=401, code="UNAUTHENTICATED")
            assert response.headers["www-authenticate"] == "Bearer"

        bad = client.get(
            "/v1/projects",
            headers={"Authorization": "Bearer wrong-token-000000000000000000000"},
        )
        assert_error(bad, status=401, code="UNAUTHENTICATED")

        # The agent has read/generate/asset:write but not asset:delete.
        assert_error(
            client.delete(f"/v1/assets/{uuid.uuid4()}", headers=AGENT),
            status=403,
            code="FORBIDDEN",
        )
        # A project outside the principal's membership is indistinguishable
        # from a missing resource.
        assert_error(
            client.get("/v1/jobs", params={"project_id": "lab"}, headers=AGENT),
            status=404,
            code="NOT_FOUND",
        )
        assert_error(
            client.get("/v1/jobs", headers=OPERATOR), status=422, code="INVALID_INPUT"
        )
        assert_error(client.get("/v1/unknown"), status=404, code="NOT_FOUND")


def test_operator_and_agent_share_jobs_and_assets(make_client) -> None:
    with make_client() as (client, _container):
        operator_job = run_job(client, OPERATOR, "share-op-0001", prompt="operator")
        agent_job = run_job(client, AGENT, "share-agent-0001", prompt="agent")
        assert operator_job["state"] == agent_job["state"] == "SUCCEEDED"
        assert operator_job["principal_id"] == "operator"
        assert agent_job["principal_id"] == "bot"

        assert get_job(client, AGENT, operator_job["id"])["id"] == operator_job["id"]
        assert get_job(client, OPERATOR, agent_job["id"])["id"] == agent_job["id"]

        operator_asset = get_asset(client, AGENT, operator_job["artifact_ids"][0])
        agent_asset = get_asset(client, OPERATOR, agent_job["artifact_ids"][0])
        assert operator_asset["id"] == operator_job["artifact_ids"][0]
        assert agent_asset["id"] == agent_job["artifact_ids"][0]

        lab_job = run_job(
            client, OPERATOR, "share-lab-0001", project_id="lab", prompt="lab"
        )
        assert_error(
            client.get(f"/v1/jobs/{lab_job['id']}", headers=AGENT),
            status=404,
            code="NOT_FOUND",
        )
        assert get_job(client, OPERATOR, lab_job["id"])["id"] == lab_job["id"]


def test_session_cookie_origin_and_revocation(make_client) -> None:
    config = base_config(allowed_origins=["http://127.0.0.1:5173"])
    origin = {"Origin": "http://127.0.0.1:5173"}
    token = OPERATOR["Authorization"].split()[1]
    with make_client(config=config) as (client, _container):
        assert_error(
            client.post("/v1/session", json={"token": token}),
            status=403,
            code="FORBIDDEN",
        )
        assert_error(
            client.post(
                "/v1/session",
                json={"token": token},
                headers={"Origin": "http://evil.example"},
            ),
            status=403,
            code="FORBIDDEN",
        )
        login = client.post("/v1/session", json={"token": token}, headers=origin)
        assert login.status_code == 200, login.text
        assert_contract("Session", login.json())
        cookie = login.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "Path=/v1" in cookie
        assert client.get("/v1/session").status_code == 200

        # Cookie-authenticated state changes require the exact Origin.
        body = {
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "cookie", "seed": 1},
        }
        assert_error(
            client.post("/v1/jobs", json=body, headers={"Idempotency-Key": "cookie-key-0001"}),
            status=403,
            code="FORBIDDEN",
        )
        accepted = client.post(
            "/v1/jobs",
            json=body,
            headers={**origin, "Idempotency-Key": "cookie-key-0001"},
        )
        assert accepted.status_code == 202, accepted.text
        assert_contract("Job", accepted.json())

        assert_error(
            client.delete("/v1/session"), status=403, code="FORBIDDEN"
        )
        assert client.delete("/v1/session", headers=origin).status_code == 204
        assert_error(client.get("/v1/session"), status=401, code="UNAUTHENTICATED")
        assert_error(
            client.delete("/v1/session", headers=OPERATOR), status=403, code="FORBIDDEN"
        )


def test_token_rotation_invalidates_existing_sessions(tmp_path: Path, make_client) -> None:
    old_token = "old-operator-token-00000000000000001"
    new_token = "new-operator-token-00000000000000002"

    def config(token: str) -> dict:
        return base_config(
            projects=[{"id": "demo", "name": "Demo"}],
            principals=[
                {
                    "id": "operator",
                    "role": "operator",
                    "scopes": [
                        "read",
                        "generate",
                        "asset:write",
                        "asset:delete",
                        "session",
                    ],
                    "token_sha256": token_digest(token),
                    "projects": ["demo"],
                }
            ],
        )

    config_path = write_config(tmp_path / "studio.yaml", config(old_token))
    data_dir = tmp_path / "data"
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        login = client.post("/v1/session", json={"token": old_token})
        assert login.status_code == 200, login.text
        cookie = login.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        assert client.get("/v1/session").status_code == 200

    write_config(config_path, config(new_token))
    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        client.cookies.set("studio_session", cookie, path="/v1")
        stale = client.get("/v1/session")
        assert_error(stale, status=401, code="UNAUTHENTICATED")
        assert client.post("/v1/session", json={"token": new_token}).status_code == 200
        assert_error(
            client.post("/v1/session", json={"token": old_token}),
            status=401,
            code="UNAUTHENTICATED",
        )


# ---------------------------------------------------------------------------
# A03 — submission, idempotency and schema validation
# ---------------------------------------------------------------------------
def test_submit_is_idempotent_and_rejects_conflicts(make_client) -> None:
    with make_client() as (client, container):
        first = submit_ok(client, OPERATOR, "idem-key-00001", prompt="one")
        replay = submit(client, OPERATOR, "idem-key-00001", prompt="one")
        assert replay.status_code == 202
        assert replay.json()["id"] == first["id"]
        assert replay.headers["Location"] == f"/v1/jobs/{first['id']}"

        conflict = submit(client, OPERATOR, "idem-key-00001", prompt="two")
        assert_error(conflict, status=409, code="IDEMPOTENCY_CONFLICT")

        other = submit_ok(client, OPERATOR, "idem-key-00002", prompt="one")
        assert other["id"] != first["id"]
        with container.db.connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert count == 2


def test_submit_schema_actor_and_priority_rules(make_client) -> None:
    with make_client() as (client, container):
        missing = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "schema-key-0001"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"seed": 1},
            },
        )
        assert_error(missing, status=422, code="INVALID_INPUT")

        undefined = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "schema-key-0002"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x", "bogus": 1},
            },
        )
        assert_error(undefined, status=422, code="INVALID_INPUT")

        spoof = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "schema-key-0003"},
            json={
                "project_id": "demo",
                "principal_id": "operator",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x"},
            },
        )
        assert_error(spoof, status=422, code="INVALID_INPUT")

        short_key = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "short"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x"},
            },
        )
        assert_error(short_key, status=422, code="INVALID_INPUT")

        unknown_model = submit(
            client, OPERATOR, "schema-key-0004", model="no-such-model"
        )
        assert_error(unknown_model, status=404, code="NOT_FOUND")

        agent_job = submit_ok(
            client, AGENT, "schema-key-0005", priority="interactive", prompt="agent"
        )
        assert agent_job["principal_id"] == "bot"
        assert agent_job["priority"] == "normal"
        operator_job = submit_ok(
            client, OPERATOR, "schema-key-0006", priority="interactive", prompt="op"
        )
        assert operator_job["priority"] == "interactive"

        # A raw NaN cannot be framed as JSON; it must not create a job.
        raw = (
            b'{"project_id":"demo","model":{"id":"mock-image","version":"1"},'
            b'"parameters":{"prompt":"x","seed":NaN}}'
        )
        invalid = client.post(
            "/v1/jobs",
            headers={
                **OPERATOR,
                "Idempotency-Key": "schema-key-0007",
                "Content-Type": "application/json",
            },
            content=raw,
        )
        assert invalid.status_code in (400, 422), invalid.text
        assert invalid.json()["code"] == "INVALID_INPUT"
        with container.db.connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert count == 2


# ---------------------------------------------------------------------------
# A04/A05 — exclusivity, fairness and cancellation
# ---------------------------------------------------------------------------
def test_gpu_lane_is_exclusive_and_cancellation_is_clean(make_client) -> None:
    config = base_config(models=GPU_IMAGE_MODELS)
    with make_client(config=config) as (client, container):
        first = submit_ok(
            client, OPERATOR, "gpu-key-00001", simulate="stall", prompt="first"
        )
        first = wait_job(client, OPERATOR, first["id"], ("RUNNING",))
        gpu = client.get("/v1/gpu", headers=OPERATOR)
        assert gpu.status_code == 200
        assert_contract("Gpu", gpu.json())
        assert gpu.json()["state"] == "RESERVED"
        assert gpu.json()["active_job_id"] == first["id"]
        assert _active_slots(container, "gpu") == 1

        second = submit_ok(
            client, OPERATOR, "gpu-key-00002", simulate="stall", prompt="second"
        )
        third = submit_ok(client, OPERATOR, "gpu-key-00003", prompt="third")
        assert get_job(client, OPERATOR, second["id"])["state"] == "QUEUED"
        assert get_job(client, OPERATOR, third["id"])["state"] == "QUEUED"
        assert _active_slots(container, "gpu") == 1

        # QUEUED cancels immediately.
        cancelled = client.post(f"/v1/jobs/{third['id']}/cancel", headers=OPERATOR)
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "CANCELLED"
        assert cancelled.json()["artifact_ids"] == []

        # RUNNING goes through CANCELLING and leaves no artifacts.
        pending = client.post(f"/v1/jobs/{first['id']}/cancel", headers=OPERATOR)
        assert pending.status_code == 200
        assert pending.json()["state"] in ("CANCELLING", "CANCELLED")
        first = wait_job(client, OPERATOR, first["id"], ("CANCELLED",))
        assert first["artifact_ids"] == []

        second = wait_job(client, OPERATOR, second["id"], ("RUNNING",))
        gpu = client.get("/v1/gpu", headers=OPERATOR).json()
        assert gpu["active_job_id"] == second["id"]
        assert _active_slots(container, "gpu") == 1
        client.post(f"/v1/jobs/{second['id']}/cancel", headers=OPERATOR)
        wait_job(client, OPERATOR, second["id"], ("CANCELLED",))

        for job_id in (first["id"], second["id"], third["id"]):
            assert get_job(client, OPERATOR, job_id)["artifact_ids"] == []
            assert container.assets.artifacts_for_job(job_id) == []
        assert objects_files(container.settings.data_dir) == []
        assert _active_slots(container, "gpu") == 0


def test_cpu_lane_runs_two_jobs_concurrently(make_client) -> None:
    with make_client() as (client, container):
        first = submit_ok(client, OPERATOR, "cpu-key-00001", simulate="stall")
        second = submit_ok(client, OPERATOR, "cpu-key-00002", simulate="stall")
        first = wait_job(client, OPERATOR, first["id"], ("RUNNING",))
        second = wait_job(client, OPERATOR, second["id"], ("RUNNING",))
        assert first["state"] == second["state"] == "RUNNING"
        assert _active_slots(container, "cpu") == 2
        for job in (first, second):
            client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
            wait_job(client, OPERATOR, job["id"], ("CANCELLED",))


def test_interactive_fairness_after_three_interactive_jobs(make_client) -> None:
    config = base_config(models=GPU_IMAGE_MODELS)
    with make_client(config=config) as (client, _container):
        first = submit_ok(
            client,
            OPERATOR,
            "fair-key-00001",
            priority="interactive",
            simulate="stall",
            prompt="one",
        )
        wait_job(client, OPERATOR, first["id"], ("RUNNING",))
        second = submit_ok(
            client,
            OPERATOR,
            "fair-key-00002",
            priority="interactive",
            simulate="stall",
            prompt="two",
        )
        third = submit_ok(
            client,
            OPERATOR,
            "fair-key-00003",
            priority="interactive",
            simulate="stall",
            prompt="three",
        )
        normal = submit_ok(
            client,
            OPERATOR,
            "fair-key-00004",
            priority="normal",
            simulate="stall",
            prompt="normal",
        )
        fourth = submit_ok(
            client,
            OPERATOR,
            "fair-key-00005",
            priority="interactive",
            simulate="stall",
            prompt="four",
        )
        for job in (second, third, normal, fourth):
            assert get_job(client, OPERATOR, job["id"])["state"] == "QUEUED"

        client.post(f"/v1/jobs/{first['id']}/cancel", headers=OPERATOR)
        wait_job(client, OPERATOR, first["id"], ("CANCELLED",))

        order = [second, third, normal, fourth]
        for expected in order:
            expected = wait_job(client, OPERATOR, expected["id"], ("RUNNING",))
            running = [
                job_id
                for job_id in (second["id"], third["id"], normal["id"], fourth["id"])
                if get_job(client, OPERATOR, job_id)["state"] == "RUNNING"
            ]
            assert running == [expected["id"]]
            client.post(f"/v1/jobs/{expected['id']}/cancel", headers=OPERATOR)
            wait_job(client, OPERATOR, expected["id"], ("CANCELLED",))


def test_cancel_at_the_post_processing_commit_barrier(make_client) -> None:
    with make_client() as (client, container):
        principal = container.settings.principal("operator")

        async def cancel_before_commit(job_id: str, _fence: str) -> None:
            container.jobs.request_cancel(principal, job_id)

        container.dispatcher._before_commit = cancel_before_commit
        job = submit_ok(client, OPERATOR, "barrier-key-0001", prompt="barrier")
        final = wait_terminal(client, OPERATOR, job["id"])
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
        assert final["error"] is None
        assert container.assets.artifacts_for_job(job["id"]) == []
        assert objects_files(container.settings.data_dir) == []


def test_cancel_at_the_loading_barrier_with_a_scripted_runtime(make_client) -> None:
    with make_client() as (client, container):
        real_runtime = container.runtime
        scripted = ScriptedRuntime(hold_at="LOADING")
        container.runtime = scripted
        try:
            job = submit_ok(client, OPERATOR, "loading-key-0001", prompt="loading")
            assert scripted.loading.wait(10), "scripted runtime never entered LOADING"
            pending = client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
            assert pending.status_code == 200
            assert pending.json()["state"] in ("CANCELLING", "CANCELLED")
            final = wait_terminal(client, OPERATOR, job["id"])
            assert final["state"] == "CANCELLED"
            assert final["artifact_ids"] == []
            assert scripted.cancel_calls
            assert (scripted.finish_calls and scripted.finish_calls[-1][1] is False)
        finally:
            container.runtime = real_runtime


def test_success_first_makes_a_later_cancel_idempotent(make_client) -> None:
    with make_client() as (client, _container):
        job = run_job(client, OPERATOR, "success-key-0001", prompt="success")
        assert job["state"] == "SUCCEEDED"
        assert job["artifact_ids"]
        after = client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
        assert after.status_code == 200
        assert after.json()["state"] == "SUCCEEDED"
        assert after.json()["artifact_ids"] == job["artifact_ids"]


# ---------------------------------------------------------------------------
# A06 — restart recovery
# ---------------------------------------------------------------------------
def test_restart_interrupts_in_flight_and_resumes_queued(tmp_path: Path, make_client) -> None:
    config = base_config(models=GPU_IMAGE_MODELS)
    config_path = write_config(tmp_path / "studio.yaml", config)
    data_dir = tmp_path / "data"

    with make_client(config_path=config_path, data_dir=data_dir) as (client, container):
        succeeded = run_job(client, OPERATOR, "restart-key-0001", prompt="keep")
        assert succeeded["state"] == "SUCCEEDED"
        artifact_id = succeeded["artifact_ids"][0]
        content = download(client, OPERATOR, artifact_id)
        assert content.status_code == 200
        original = content.content

        running = submit_ok(
            client, OPERATOR, "restart-key-0002", simulate="stall", prompt="interrupt"
        )
        wait_job(client, OPERATOR, running["id"], ("RUNNING",))
        queued = submit_ok(client, OPERATOR, "restart-key-0003", prompt="resume")
        assert get_job(client, OPERATOR, queued["id"])["state"] == "QUEUED"

    orphan = seed_object(data_dir, data=b"unregistered")
    seed_staging(data_dir, "deadbeef-fence", b"partial")

    with make_client(config_path=config_path, data_dir=data_dir) as (client, container):
        interrupted = wait_job(
            client, OPERATOR, running["id"], ("INTERRUPTED",), timeout=20
        )
        assert interrupted["error"] == {
            "code": "RESTARTED",
            "message": "Interrupted",
        }
        assert interrupted["artifact_ids"] == []
        resumed = wait_job(client, OPERATOR, queued["id"], ("SUCCEEDED",), timeout=20)
        assert resumed["artifact_ids"]

        kept = get_job(client, OPERATOR, succeeded["id"])
        assert kept["state"] == "SUCCEEDED"
        assert download(client, OPERATOR, artifact_id).content == original

        with container.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE fence IS NOT NULL"
            ).fetchone()[0] == 0
        assert staging_dirs(data_dir) == []
        assert not orphan.exists()
        quarantined = data_dir / "quarantine" / orphan.name
        assert quarantined.exists()
        assert quarantined.read_bytes() == b"unregistered"


def test_restart_recovers_every_non_terminal_state(tmp_path: Path, make_client) -> None:
    config_path = write_config(tmp_path / "studio.yaml", base_config())
    data_dir = tmp_path / "data"

    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        succeeded = run_job(client, OPERATOR, "states-key-0001", prompt="keep")
        artifact_id = succeeded["artifact_ids"][0]
        original = download(client, OPERATOR, artifact_id).content

    states = [
        ("PREPARING", "gpu:0", "gpu"),
        ("LOADING", "cpu:0", "cpu"),
        ("RUNNING", "cpu:1", "cpu"),
        ("POST_PROCESSING", "remote:0", "remote"),
        ("CANCELLING", None, "cpu"),
    ]
    seeded: dict[str, str] = {}
    for index, (state, slot, lane) in enumerate(states):
        fence = str(uuid.uuid4())
        job_id = seed_job_row(
            data_dir, state=state, fence=fence, slot_id=slot, lane=lane
        )
        seeded[state] = job_id
        seed_staging(data_dir, fence, b"partial")
    orphan = seed_object(data_dir, data=b"orphan")

    with make_client(config_path=config_path, data_dir=data_dir) as (client, _container):
        for state, job_id in seeded.items():
            document = wait_job(client, OPERATOR, job_id, ("INTERRUPTED",), timeout=20)
            assert document["error"] == {
                "code": "RESTARTED",
                "message": "Interrupted",
            }, state
            assert document["artifact_ids"] == []
        kept = get_job(client, OPERATOR, succeeded["id"])
        assert kept["state"] == "SUCCEEDED"
        assert download(client, OPERATOR, artifact_id).content == original
        assert staging_dirs(data_dir) == []
        assert not orphan.exists()
        assert (data_dir / "quarantine" / orphan.name).exists()
        assert query_one(
            data_dir, "SELECT COUNT(*) FROM slots WHERE job_id IS NOT NULL"
        ) == 0


# ---------------------------------------------------------------------------
# A09/A10/A11 — import, generation, assets, ranges and determinism
# ---------------------------------------------------------------------------
def test_import_and_generate_round_trip(make_client) -> None:
    with make_client() as (client, _container):
        uploaded = fixtures.png_checkerboard()
        imported = import_asset(
            client, OPERATOR, "roundtrip-key-01", uploaded, filename="upload.png"
        )
        assert imported.status_code == 201, imported.text
        assert imported.headers["Location"] == f"/v1/assets/{imported.json()['id']}"
        asset = imported.json()
        assert_contract("Asset", asset)
        assert asset["origin"] == "imported"
        assert asset["mock"] is False
        assert asset["job_id"] is None
        assert asset["sha256"] == sha256_hex(uploaded)
        assert asset["bytes"] == len(uploaded)
        assert download(client, OPERATOR, asset["id"]).content == uploaded
        parse_png(uploaded)

        job = run_job(
            client,
            OPERATOR,
            "roundtrip-key-02",
            prompt="roundtrip",
            seed=5,
            input_asset_ids=[asset["id"]],
        )
        assert job["state"] == "SUCCEEDED"
        assert job["input_asset_ids"] == [asset["id"]]
        generated = get_asset(client, OPERATOR, job["artifact_ids"][0])
        generated_bytes = download(client, OPERATOR, generated["id"]).content
        parse_png(generated_bytes)
        assert generated["origin"] == "mock"
        assert generated["mock"] is True
        assert generated["job_id"] == job["id"]

        reimported = import_asset(
            client,
            OPERATOR,
            "roundtrip-key-03",
            generated_bytes,
            filename="generated.png",
        )
        assert reimported.status_code == 201
        again = reimported.json()
        assert again["sha256"] == generated["sha256"]
        assert again["bytes"] == generated["bytes"]
        assert download(client, OPERATOR, again["id"]).content == generated_bytes


def test_audio_mesh_and_voxel_artifacts_parse(make_client) -> None:
    with make_client() as (client, _container):
        audio = run_job(client, OPERATOR, "media-key-00001", model="mock-audio")
        assert audio["state"] == "SUCCEEDED"
        audio_asset = get_asset(client, OPERATOR, audio["artifact_ids"][0])
        assert audio_asset["media_type"] == "audio/wav"
        wav = parse_wav(download(client, OPERATOR, audio_asset["id"]).content)
        assert wav["sample_rate"] > 0 and wav["frames"] > 0
        audio_inspection = inspection(client, OPERATOR, audio_asset["id"])
        assert any(preview["kind"] == "waveform" for preview in audio_inspection["previews"])
        waveform = next(
            preview for preview in audio_inspection["previews"] if preview["kind"] == "waveform"
        )
        parse_png(download(client, OPERATOR, waveform["asset_id"]).content)

        mesh = run_job(client, OPERATOR, "media-key-00002", model="mock-mesh")
        mesh_asset = get_asset(client, OPERATOR, mesh["artifact_ids"][0])
        assert mesh_asset["media_type"] == "model/gltf-binary"
        glb = parse_glb(download(client, OPERATOR, mesh_asset["id"]).content)
        assert glb["primitives"] >= 1
        mesh_inspection = inspection(client, OPERATOR, mesh_asset["id"])
        assert mesh_inspection["metadata"]["primitive_count"] >= 1

        voxel = run_job(client, OPERATOR, "media-key-00003", model="mock-voxel")
        voxel_asset = get_asset(client, OPERATOR, voxel["artifact_ids"][0])
        assert voxel_asset["media_type"] == "application/vnd.creation-studio.voxel+json"
        document = parse_voxel(download(client, OPERATOR, voxel_asset["id"]).content)
        assert document["dimensions"]
        voxel_inspection = inspection(client, OPERATOR, voxel_asset["id"])
        assert voxel_inspection["metadata"]["dimensions"] == document["dimensions"]
        assert voxel_inspection["metadata"]["occupied_cells"] == document["occupied"]


def test_same_seed_and_prompt_produce_the_same_bytes(make_client) -> None:
    with make_client() as (client, _container):
        first = run_job(client, OPERATOR, "seed-key-00001", prompt="same", seed=42)
        second = run_job(client, OPERATOR, "seed-key-00002", prompt="same", seed=42)
        third = run_job(client, OPERATOR, "seed-key-00003", prompt="same", seed=43)
        first_asset = get_asset(client, OPERATOR, first["artifact_ids"][0])
        second_asset = get_asset(client, OPERATOR, second["artifact_ids"][0])
        third_asset = get_asset(client, OPERATOR, third["artifact_ids"][0])
        assert first_asset["sha256"] == second_asset["sha256"]
        assert first_asset["bytes"] == second_asset["bytes"]
        assert download(client, OPERATOR, first_asset["id"]).content == download(
            client, OPERATOR, second_asset["id"]
        ).content
        assert third_asset["sha256"] != first_asset["sha256"]


def test_previews_and_provenance_links(make_client) -> None:
    with make_client() as (client, _container):
        job = run_job(client, OPERATOR, "preview-key-0001", prompt="preview")
        source = get_asset(client, OPERATOR, job["artifact_ids"][0])
        assert source["role"] == "source"
        assert source["parent_asset_ids"] == []
        document = inspection(client, OPERATOR, source["id"])
        assert document["previews"]
        preview = document["previews"][0]
        assert preview["content_url"] == f"/v1/assets/{preview['asset_id']}/content"
        preview_asset = get_asset(client, OPERATOR, preview["asset_id"])
        assert preview_asset["role"] == "preview"
        assert preview_asset["origin"] == "derived"
        assert preview_asset["parent_asset_ids"] == [source["id"]]
        parse_png(download(client, OPERATOR, preview_asset["id"]).content)
        # Preview assets are reached through inspection, not the job summary.
        assert preview_asset["id"] not in job["artifact_ids"]

        listing = client.get(
            "/v1/assets", params={"project_id": "demo"}, headers=OPERATOR
        )
        assert listing.status_code == 200
        assert_contract("AssetPage", listing.json())
        ids = {item["id"] for item in listing.json()["items"]}
        assert source["id"] in ids and preview_asset["id"] in ids


def test_range_requests_and_download_headers(make_client) -> None:
    with make_client() as (client, _container):
        job = run_job(client, OPERATOR, "range-key-0001", prompt="range")
        asset = get_asset(client, OPERATOR, job["artifact_ids"][0])
        data = download(client, OPERATOR, asset["id"]).content
        total = len(data)
        assert total == asset["bytes"]

        full = download(client, OPERATOR, asset["id"])
        assert full.status_code == 200
        assert full.headers["content-type"] == asset["media_type"]
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["x-content-type-options"] == "nosniff"
        assert full.headers["content-length"] == str(total)
        assert full.headers["content-disposition"].startswith("inline;")

        partial = download(client, OPERATOR, asset["id"], range_header="bytes=0-9")
        assert partial.status_code == 206
        assert partial.content == data[:10]
        assert partial.headers["content-range"] == f"bytes 0-9/{total}"
        assert partial.headers["content-length"] == "10"

        suffix = download(client, OPERATOR, asset["id"], range_header="bytes=-4")
        assert suffix.status_code == 206
        assert suffix.content == data[-4:]
        assert suffix.headers["content-range"] == f"bytes {total - 4}-{total - 1}/{total}"

        unsatisfiable = download(
            client, OPERATOR, asset["id"], range_header="bytes=999999-"
        )
        assert_error(unsatisfiable, status=416, code="UNSATISFIABLE_RANGE")
        assert unsatisfiable.headers["content-range"] == f"bytes */{total}"

        malformed = download(client, OPERATOR, asset["id"], range_header="bytes=abc")
        assert_error(malformed, status=416, code="UNSATISFIABLE_RANGE")

        attachment = download(client, OPERATOR, asset["id"], download=True)
        assert attachment.status_code == 200
        assert attachment.headers["content-disposition"].startswith("attachment;")


def test_tombstone_used_input_and_derived_assets(make_client) -> None:
    with make_client() as (client, container):
        uploaded = fixtures.png_checkerboard()
        asset = import_asset(
            client, OPERATOR, "tombstone-key-01", uploaded, filename="input.png"
        ).json()
        job = submit_ok(
            client,
            OPERATOR,
            "tombstone-key-02",
            simulate="stall",
            input_asset_ids=[asset["id"]],
        )
        wait_job(client, OPERATOR, job["id"], ("RUNNING",))
        assert_error(
            client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR),
            status=409,
            code="CONFLICT",
        )
        client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
        wait_job(client, OPERATOR, job["id"], ("CANCELLED",))
        assert client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR).status_code == 204
        assert_error(
            client.get(f"/v1/assets/{asset['id']}", headers=OPERATOR),
            status=404,
            code="NOT_FOUND",
        )
        assert client.delete(f"/v1/assets/{asset['id']}", headers=OPERATOR).status_code == 204
        listing = client.get(
            "/v1/assets", params={"project_id": "demo"}, headers=OPERATOR
        ).json()
        assert asset["id"] not in {item["id"] for item in listing["items"]}

        generated = run_job(client, OPERATOR, "tombstone-key-03", prompt="derived")
        source = get_asset(client, OPERATOR, generated["artifact_ids"][0])
        previews = inspection(client, OPERATOR, source["id"])["previews"]
        assert previews
        preview_id = previews[0]["asset_id"]
        assert client.delete(f"/v1/assets/{source['id']}", headers=OPERATOR).status_code == 204
        assert_error(
            client.get(f"/v1/assets/{source['id']}", headers=OPERATOR),
            status=404,
            code="NOT_FOUND",
        )
        # A derived asset has its own id and is not deleted with its parent.
        assert get_asset(client, OPERATOR, preview_id)["id"] == preview_id
        # Provenance is retained on the succeeded job even after the tombstone.
        kept = get_job(client, OPERATOR, generated["id"])
        assert kept["state"] == "SUCCEEDED"
        assert source["id"] in kept["artifact_ids"]


def _glb_with_external_uri() -> bytes:
    document = {
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "http://evil.example/buffer.bin", "byteLength": 12}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        "accessors": [{"componentType": 5126, "count": 3, "type": "VEC3"}],
    }
    payload = json.dumps(document, separators=(",", ":")).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    return (
        b"glTF"
        + struct.pack("<II", 2, 12 + 8 + len(payload))
        + struct.pack("<I", len(payload))
        + b"JSON"
        + payload
    )


def test_unsafe_imports_do_not_mutate_other_assets(make_client) -> None:
    with make_client() as (client, _container):
        valid = import_asset(
            client, OPERATOR, "unsafe-key-0001", fixtures.png_checkerboard(),
            filename="valid.png",
        ).json()
        original = download(client, OPERATOR, valid["id"]).content

        for index, (filename, data) in enumerate(
            [
                ("../evil.png", fixtures.png_checkerboard()),
                ("a/b.png", fixtures.png_checkerboard()),
                ("..", fixtures.png_checkerboard()),
                ("valid.png", b""),
                ("valid.png", b"not an image"),
                ("truncated.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 8),
                ("external.glb", _glb_with_external_uri()),
            ]
        ):
            response = import_asset(
                client, OPERATOR, f"unsafe-key-{index + 2:04d}", data, filename=filename
            )
            assert response.status_code in (415, 422), (filename, response.text)
            assert_error(
                response,
                status=response.status_code,
                code=response.json()["code"],
            )

        out_of_range = fixtures.voxel_document()
        out_of_range["cells"] = [[2, 0, 0, 0]]
        duplicate = fixtures.voxel_document()
        duplicate["cells"] = [[0, 0, 0, 0], [0, 0, 0, 0]]
        for index, document in enumerate((out_of_range, duplicate)):
            response = import_asset(
                client,
                OPERATOR,
                f"unsafe-voxel-{index:04d}",
                json.dumps(document).encode("utf-8"),
                filename="bad.voxel.json",
            )
            assert_error(response, status=422, code="INVALID_INPUT")

        wrong_type = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "valid.png"},
            headers={**OPERATOR, "Idempotency-Key": "unsafe-key-0100"},
            json={"not": "bytes"},
        )
        assert_error(wrong_type, status=415, code="UNSUPPORTED_MEDIA")

        assert get_asset(client, OPERATOR, valid["id"])["sha256"] == valid["sha256"]
        assert download(client, OPERATOR, valid["id"]).content == original


def test_disk_full_and_oversize_do_not_mutate_other_assets(
    make_client, monkeypatch
) -> None:
    config = base_config(limits={"upload_bytes": 1024})
    with make_client(config=config) as (client, _container):
        valid = import_asset(
            client, OPERATOR, "disk-key-0001", fixtures.png_checkerboard(),
            filename="valid.png",
        ).json()
        original = download(client, OPERATOR, valid["id"]).content

        oversized = import_asset(
            client,
            OPERATOR,
            "disk-key-0002",
            b"\x89PNG\r\n\x1a\n" + b"x" * 2048,
            filename="large.png",
        )
        assert_error(oversized, status=413, code="TOO_LARGE")

        monkeypatch.setattr("studio.storage.objects.free_bytes", lambda _path: 0)
        full = import_asset(
            client, OPERATOR, "disk-key-0003", fixtures.png_checkerboard(),
            filename="full.png",
        )
        assert_error(full, status=503, code="DISK_FULL")

        job = submit_ok(client, OPERATOR, "disk-key-0004", prompt="disk full")
        failed = wait_terminal(client, OPERATOR, job["id"])
        assert failed["state"] == "FAILED"
        assert failed["error"]["code"] == "DISK_FULL"
        assert failed["artifact_ids"] == []

        assert get_asset(client, OPERATOR, valid["id"])["sha256"] == valid["sha256"]
        assert download(client, OPERATOR, valid["id"]).content == original


def test_storage_rejects_symlinks_hardlinks_and_escapes(tmp_path: Path) -> None:
    store = ObjectStore(tmp_path / "store", LimitsSettings())
    store.ensure_layout()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")

    def candidate(path: str) -> ArtifactCandidate:
        return ArtifactCandidate(
            relative_path=path,
            role="source",
            format="png",
            media_type="image/png",
            preview_kind=None,
            parent_paths=(),
            metadata={},
        )

    symlink_staging = store.new_staging("symlink-fence")
    (symlink_staging / "link.png").symlink_to(outside)
    with pytest.raises(StorageError) as symlink_error:
        store.collect([candidate("link.png")], symlink_staging)
    assert symlink_error.value.code == "ARTIFACT_INVALID"

    hardlink_staging = store.new_staging("hardlink-fence")
    (hardlink_staging / "hard.png").write_bytes(b"linked")
    import os

    os.link(hardlink_staging / "hard.png", tmp_path / "hard-copy.bin")
    with pytest.raises(StorageError) as hardlink_error:
        store.collect([candidate("hard.png")], hardlink_staging)
    assert hardlink_error.value.code == "ARTIFACT_INVALID"

    escape_staging = store.new_staging("escape-fence")
    with pytest.raises(StorageError) as escape_error:
        store.collect([candidate("../outside.bin")], escape_staging)
    assert escape_error.value.code == "ARTIFACT_INVALID"


# ---------------------------------------------------------------------------
# A12 — API operations
# ---------------------------------------------------------------------------
def test_cursor_tampering_and_scope_mismatch(make_client) -> None:
    with make_client() as (client, _container):
        for index in range(3):
            submit_ok(client, OPERATOR, f"cursor-key-{index:04d}", prompt=str(index))
        page = client.get(
            "/v1/jobs", params={"project_id": "demo", "limit": 1}, headers=OPERATOR
        ).json()
        assert page["next_cursor"]

        tampered = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "cursor": page["next_cursor"] + "x"},
            headers=OPERATOR,
        )
        assert_error(tampered, status=422, code="INVALID_INPUT")
        malformed = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "cursor": "not-a-cursor"},
            headers=OPERATOR,
        )
        assert_error(malformed, status=422, code="INVALID_INPUT")
        cross_scope = client.get(
            "/v1/assets",
            params={"project_id": "demo", "cursor": page["next_cursor"]},
            headers=OPERATOR,
        )
        assert_error(cross_scope, status=422, code="INVALID_INPUT")
        for limit in (0, 101):
            response = client.get(
                "/v1/jobs",
                params={"project_id": "demo", "limit": limit},
                headers=OPERATOR,
            )
            assert_error(response, status=422, code="INVALID_INPUT")


def test_rate_limit_retry_after_and_idempotent_replay(make_client) -> None:
    config = base_config(limits={"generate_per_minute": 2})
    with make_client(config=config) as (client, _container):
        first = submit_ok(client, OPERATOR, "limit-key-0001")
        second = submit_ok(client, OPERATOR, "limit-key-0002")
        limited = submit(client, OPERATOR, "limit-key-0003")
        assert_error(limited, status=429, code="RATE_LIMITED")
        assert int(limited.headers["retry-after"]) >= 1

        replay = submit(client, OPERATOR, "limit-key-0001")
        assert replay.status_code == 202
        assert replay.json()["id"] == first["id"]
        assert submit(client, OPERATOR, "limit-key-0004").status_code == 429
        assert second["id"] != first["id"]


def test_inactive_backend_returns_503(make_client) -> None:
    config = base_config()
    config["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:9",
    }
    with make_client(config=config) as (client, _container):
        response = submit(
            client, OPERATOR, "inactive-key-0001", model="stable-audio"
        )
        assert_error(response, status=503, code="MODEL_UNAVAILABLE")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Integration defect: build_adapters drops a disabled mock backend, so its "
        "models are unregistered and submit returns 404 instead of the configured "
        "but unavailable 503 required by docs/API_SPEC.md (A12)."
    ),
)
def test_disabled_mock_backend_is_503_not_404(make_client) -> None:
    config = base_config(backend_enabled=False)
    with make_client(config=config) as (client, _container):
        response = submit(client, OPERATOR, "inactive-mock-0001")
        assert_error(response, status=503, code="MODEL_UNAVAILABLE")


def test_wait_reason_is_a_public_enum(make_client) -> None:
    config = base_config(
        models=GPU_IMAGE_MODELS, runtime={"free_mib": 100, "total_mib": 24576}
    )
    with make_client(config=config) as (client, _container):
        job = submit_ok(client, OPERATOR, "wait-key-0001", prompt="wait")
        deadline = time.monotonic() + 20
        document = get_job(client, OPERATOR, job["id"])
        while document["wait_reason"] != "gpu_memory" and time.monotonic() < deadline:
            time.sleep(0.02)
            document = get_job(client, OPERATOR, job["id"])
        assert document["wait_reason"] == "gpu_memory"
        assert document["state"] == "QUEUED"
        assert document["wait_reason"] in PUBLIC_WAIT_REASONS
        client.post(f"/v1/jobs/{job['id']}/cancel", headers=OPERATOR)
        assert wait_job(client, OPERATOR, job["id"], ("CANCELLED",))["state"] == "CANCELLED"


def test_tag_replacement_and_validation(make_client) -> None:
    with make_client() as (client, _container):
        asset = import_asset(
            client, OPERATOR, "tags-key-0001", fixtures.png_checkerboard(),
            filename="tagged.png",
        ).json()
        first = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=AGENT,
            json={"tags": ["alpha", "beta"]},
        )
        assert first.status_code == 200, first.text
        assert_contract("Asset", first.json())
        assert first.json()["tags"] == ["alpha", "beta"]
        second = client.patch(
            f"/v1/assets/{asset['id']}", headers=OPERATOR, json={"tags": ["gamma"]}
        )
        assert second.status_code == 200
        assert second.json()["tags"] == ["gamma"]
        empty = client.patch(
            f"/v1/assets/{asset['id']}", headers=OPERATOR, json={"tags": []}
        )
        assert empty.status_code == 200
        assert empty.json()["tags"] == []

        invalid = client.patch(
            f"/v1/assets/{asset['id']}", headers=OPERATOR, json={"tags": ["Bad"]}
        )
        assert_error(invalid, status=422, code="INVALID_INPUT")
        duplicate = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=OPERATOR,
            json={"tags": ["a", "a"]},
        )
        assert_error(duplicate, status=422, code="INVALID_INPUT")
        too_many = client.patch(
            f"/v1/assets/{asset['id']}",
            headers=OPERATOR,
            json={"tags": [f"t{index}" for index in range(33)]},
        )
        assert_error(too_many, status=422, code="INVALID_INPUT")


# ---------------------------------------------------------------------------
# A17 — model-free, network-free full pipeline
# ---------------------------------------------------------------------------
def test_model_free_import_and_offline_pipeline(tmp_path: Path, make_client) -> None:
    import subprocess
    import sys

    forbidden = ("torch", "diffusers", "transformers", "stable_audio", "tensorrt")
    script = (
        "import sys\n"
        "import studio.app\n"
        "forbidden = [name for name in sys.modules if name.split('.')[0] in "
        f"{forbidden!r}]\n"
        "assert not forbidden, forbidden\n"
        "print('ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert "ok" in completed.stdout

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    assert list(models_dir.iterdir()) == []

    with network_disabled():
        with make_client() as (client, _container):
            for index, model in enumerate(
                ("mock-image", "mock-audio", "mock-mesh", "mock-voxel")
            ):
                job = run_job(
                    client,
                    OPERATOR,
                    f"offline-key-{index:04d}",
                    model=model,
                    prompt=f"offline {model}",
                )
                assert job["state"] == "SUCCEEDED"
                assert job["artifact_ids"]
                assert download(client, OPERATOR, job["artifact_ids"][0]).status_code == 200
