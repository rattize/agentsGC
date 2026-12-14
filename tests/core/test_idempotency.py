"""A03: idempotent, schema-checked job submission."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from studio.api.errors import ApiError
from tests.core.conftest import assert_schema
from tests.core.fakes import FakeClock, build_container, core_app

PAYLOAD = {
    "project_id": "demo",
    "model": {"id": "mock-image", "version": "1"},
    "parameters": {"prompt": "sunrise", "seed": 12},
}


def test_concurrent_duplicate_submit_creates_one_row(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = list(
            pool.map(
                lambda _: container.jobs.submit(principal, PAYLOAD, "concurrent-key-01"),
                range(4),
            )
        )
    assert {job["id"] for job in jobs} == {jobs[0]["id"]}
    with container.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM idempotency").fetchone()[0] == 1


def test_same_key_different_body_conflicts(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    first = container.jobs.submit(principal, PAYLOAD, "conflict-key-01")
    changed = {**PAYLOAD, "parameters": {"prompt": "other", "seed": 12}}
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(principal, changed, "conflict-key-01")
    assert excinfo.value.status == 409
    assert excinfo.value.code == "IDEMPOTENCY_CONFLICT"
    replay = container.jobs.submit(principal, PAYLOAD, "conflict-key-01")
    assert replay["id"] == first["id"]


def test_schema_mismatch_is_422(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(
            principal,
            {**PAYLOAD, "parameters": {"seed": 1}},
            "schema-key-0001",
        )
    assert excinfo.value.status == 422
    assert excinfo.value.code == "INVALID_INPUT"


def test_undefined_parameter_is_422(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(
            principal,
            {**PAYLOAD, "parameters": {"prompt": "x", "strength": 1.0}},
            "undefined-key-01",
        )
    assert excinfo.value.status == 422


def test_non_finite_parameter_is_422(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(
            principal,
            {**PAYLOAD, "parameters": {"prompt": "x", "seed": 1.0, "strength": float("inf")}},
            "nonfinite-key-01",
        )
    assert excinfo.value.status == 422


def test_submit_returns_202_with_location(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        response = client.post(
            "/v1/jobs",
            headers={
                "Authorization": "Bearer fixture-operator-token-0000000000000001",
                "Idempotency-Key": "location-key-01",
            },
            json=PAYLOAD,
        )
        assert response.status_code == 202
        job = response.json()
        assert_schema("Job", job)
        assert response.headers["location"] == f"/v1/jobs/{job['id']}"
        assert job["state"] == "QUEUED"
        assert job["principal_id"] == "operator"
        assert job["parameters"] == {"prompt": "sunrise", "seed": 12, "simulate": "ok"}

        replay = client.post(
            "/v1/jobs",
            headers={
                "Authorization": "Bearer fixture-operator-token-0000000000000001",
                "Idempotency-Key": "location-key-01",
            },
            json=PAYLOAD,
        )
        assert replay.status_code == 202
        assert replay.json()["id"] == job["id"]


def test_missing_idempotency_key_is_422(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        response = client.post(
            "/v1/jobs",
            headers={"Authorization": "Bearer fixture-operator-token-0000000000000001"},
            json=PAYLOAD,
        )
        assert response.status_code == 422
        assert response.json()["code"] == "INVALID_INPUT"


def test_actor_cannot_be_spoofed(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        spoofed = client.post(
            "/v1/jobs",
            headers={
                "Authorization": "Bearer fixture-agent-token-00000000000000001",
                "Idempotency-Key": "spoof-key-0001",
            },
            json={**PAYLOAD, "principal_id": "operator"},
        )
        assert spoofed.status_code == 422

    container = build_container(tmp_path / "repo", clock=FakeClock())
    principal = container.settings.principal("bot")
    job = container.jobs.submit(
        principal, {**PAYLOAD, "principal_id": "operator"}, "spoof-key-0002"
    )
    assert job["principal_id"] == "bot"


def test_agent_priority_is_forced_to_normal(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    agent = container.settings.principal("bot")
    job = container.jobs.submit(agent, {**PAYLOAD, "priority": "interactive"}, "priority-key-01")
    assert job["priority"] == "normal"
    operator = container.settings.principal("operator")
    interactive = container.jobs.submit(
        operator, {**PAYLOAD, "priority": "interactive"}, "priority-key-02"
    )
    assert interactive["priority"] == "interactive"


def test_replay_does_not_consume_a_queue_slot(tmp_path) -> None:
    config = {"limits": {"queue_per_principal": 1}}
    container = build_container(tmp_path, clock=FakeClock(), config=config)
    principal = container.settings.principal("bot")
    first = container.jobs.submit(principal, PAYLOAD, "slot-key-00001")
    replay = container.jobs.submit(principal, PAYLOAD, "slot-key-00001")
    assert replay["id"] == first["id"]
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(principal, PAYLOAD, "slot-key-00002")
    assert excinfo.value.status == 429
    assert excinfo.value.code == "QUEUE_FULL"
    assert excinfo.value.headers["Retry-After"] == "30"


def test_queue_total_limit_is_global(tmp_path) -> None:
    config = {"limits": {"queue_total": 1}}
    container = build_container(tmp_path, clock=FakeClock(), config=config)
    operator = container.settings.principal("operator")
    agent = container.settings.principal("bot")
    container.jobs.submit(operator, PAYLOAD, "total-key-00001")
    with pytest.raises(ApiError) as excinfo:
        container.jobs.submit(agent, PAYLOAD, "total-key-00002")
    assert excinfo.value.status == 429
    assert excinfo.value.code == "QUEUE_FULL"


def test_object_key_order_does_not_change_the_hash(tmp_path) -> None:
    container = build_container(tmp_path, clock=FakeClock())
    principal = container.settings.principal("bot")
    first = container.jobs.submit(
        principal,
        {
            "project_id": "demo",
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": "sunrise", "seed": 12},
        },
        "order-key-00001",
    )
    replay = container.jobs.submit(
        principal,
        {
            "model": {"version": "1", "id": "mock-image"},
            "project_id": "demo",
            "parameters": {"seed": 12, "prompt": "sunrise"},
        },
        "order-key-00001",
    )
    assert replay["id"] == first["id"]
