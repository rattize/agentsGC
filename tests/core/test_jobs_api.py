"""A02/A03/A12: job listing, isolation, cursors and cancellation permissions."""

from __future__ import annotations

from studio.core.config import FIXTURE_TOKENS, token_digest
from tests.core.conftest import assert_schema
from tests.core.fakes import core_app

OPERATOR = {"Authorization": f"Bearer {FIXTURE_TOKENS['operator']}"}
AGENT = {"Authorization": f"Bearer {FIXTURE_TOKENS['bot']}"}


def _two_project_config() -> dict:
    return {
        "projects": [
            {"id": "demo", "name": "Demo Project"},
            {"id": "lab", "name": "Agent Lab"},
        ],
        "auth": {
            "principals": [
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
                    "token_sha256": token_digest(FIXTURE_TOKENS["operator"]),
                    "projects": ["demo", "lab"],
                },
                {
                    "id": "bot",
                    "role": "agent",
                    "scopes": ["read", "generate", "asset:write"],
                    "token_sha256": token_digest(FIXTURE_TOKENS["bot"]),
                    "projects": ["demo"],
                },
            ]
        },
    }


def _submit(client, headers, key: str, project_id: str = "demo", prompt: str = "x"):
    return client.post(
        "/v1/jobs",
        headers={**headers, "Idempotency-Key": key},
        json={
            "project_id": project_id,
            "model": {"id": "mock-image", "version": "1"},
            "parameters": {"prompt": prompt},
        },
    )


def test_list_filters_and_keyset_pagination(tmp_path) -> None:
    with core_app(tmp_path) as (client, container):
        first = _submit(client, OPERATOR, "list-key-00001", prompt="one").json()
        second = _submit(client, OPERATOR, "list-key-00002", prompt="two").json()
        third = _submit(client, OPERATOR, "list-key-00003", prompt="three").json()
        container.jobs.request_cancel(
            container.settings.principal("operator"), second["id"]
        )

        page = client.get(
            "/v1/jobs", params={"project_id": "demo", "limit": 2}, headers=OPERATOR
        )
        assert page.status_code == 200
        assert_schema("JobPage", page.json())
        ids = [item["id"] for item in page.json()["items"]]
        assert ids == [third["id"], second["id"]]
        assert page.json()["next_cursor"]

        next_page = client.get(
            "/v1/jobs",
            params={
                "project_id": "demo",
                "limit": 2,
                "cursor": page.json()["next_cursor"],
            },
            headers=OPERATOR,
        )
        assert next_page.status_code == 200
        assert [item["id"] for item in next_page.json()["items"]] == [first["id"]]

        cancelled = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "state": "CANCELLED"},
            headers=OPERATOR,
        )
        assert [item["id"] for item in cancelled.json()["items"]] == [second["id"]]

        invalid = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "state": "NOPE"},
            headers=OPERATOR,
        )
        assert invalid.status_code == 422


def test_cursor_tampering_and_scope_mismatch(tmp_path) -> None:
    with core_app(tmp_path, config=_two_project_config()) as (client, _container):
        for index in range(3):
            _submit(client, OPERATOR, f"cursor-key-{index:05d}")
        page = client.get(
            "/v1/jobs", params={"project_id": "demo", "limit": 1}, headers=OPERATOR
        ).json()
        tampered = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "cursor": page["next_cursor"] + "x"},
            headers=OPERATOR,
        )
        assert tampered.status_code == 422
        assert tampered.json()["code"] == "INVALID_INPUT"

        malformed = client.get(
            "/v1/jobs",
            params={"project_id": "demo", "cursor": "not-a-cursor"},
            headers=OPERATOR,
        )
        assert malformed.status_code == 422

        cross_project = client.get(
            "/v1/jobs",
            params={"project_id": "lab", "cursor": page["next_cursor"]},
            headers=OPERATOR,
        )
        assert cross_project.status_code == 422


def test_project_isolation_and_operator_visibility(tmp_path) -> None:
    with core_app(tmp_path, config=_two_project_config()) as (client, _container):
        lab_job = _submit(client, OPERATOR, "lab-key-000001", project_id="lab").json()
        agent_job = _submit(client, AGENT, "agent-key-0001", project_id="demo").json()

        foreign = client.get(f"/v1/jobs/{lab_job['id']}", headers=AGENT)
        assert foreign.status_code == 404
        foreign_list = client.get(
            "/v1/jobs", params={"project_id": "lab"}, headers=AGENT
        )
        assert foreign_list.status_code == 404

        demo_list = client.get(
            "/v1/jobs", params={"project_id": "demo"}, headers=OPERATOR
        )
        assert agent_job["id"] in {item["id"] for item in demo_list.json()["items"]}
        assert lab_job["id"] not in {
            item["id"] for item in demo_list.json()["items"]
        }

        agent_view = client.get(
            "/v1/jobs", params={"project_id": "demo"}, headers=AGENT
        )
        assert agent_view.status_code == 200
        assert [item["id"] for item in agent_view.json()["items"]] == [agent_job["id"]]


def test_cancel_permissions(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        operator_job = _submit(client, OPERATOR, "cancel-key-0001").json()
        forbidden = client.post(
            f"/v1/jobs/{operator_job['id']}/cancel", headers=AGENT
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "FORBIDDEN"

        agent_job = _submit(client, AGENT, "cancel-key-0002").json()
        own = client.post(f"/v1/jobs/{agent_job['id']}/cancel", headers=AGENT)
        assert own.status_code == 200
        assert own.json()["state"] == "CANCELLED"
        assert own.json()["artifact_ids"] == []

        another = _submit(client, AGENT, "cancel-key-0003").json()
        by_operator = client.post(
            f"/v1/jobs/{another['id']}/cancel", headers=OPERATOR
        )
        assert by_operator.status_code == 200
        assert by_operator.json()["state"] == "CANCELLED"

        repeat = client.post(f"/v1/jobs/{another['id']}/cancel", headers=OPERATOR)
        assert repeat.status_code == 200
        assert repeat.json()["state"] == "CANCELLED"
        assert repeat.json()["revision"] == by_operator.json()["revision"]


def test_job_identifiers_and_unknown_models(tmp_path) -> None:
    with core_app(tmp_path) as (client, _container):
        assert client.get("/v1/jobs/not-a-uuid", headers=OPERATOR).status_code == 422
        assert (
            client.get(
                "/v1/jobs/00000000-0000-4000-8000-000000000000", headers=OPERATOR
            ).status_code
            == 404
        )
        unknown = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "unknown-key-01"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "9"},
                "parameters": {"prompt": "x"},
            },
        )
        assert unknown.status_code == 404


def test_input_assets_are_project_scoped(tmp_path) -> None:
    from studio.api import fixtures

    with core_app(tmp_path, config=_two_project_config()) as (client, _container):
        imported = client.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "input.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "input-import-01",
                "Content-Type": "application/octet-stream",
            },
            content=fixtures.png_checkerboard(),
        )
        assert imported.status_code == 201
        asset_id = imported.json()["id"]

        cross_project = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "cross-input-01"},
            json={
                "project_id": "lab",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x"},
                "input_asset_ids": [asset_id],
            },
        )
        assert cross_project.status_code == 404

        lab_asset = client.post(
            "/v1/assets",
            params={"project_id": "lab", "filename": "lab.png"},
            headers={
                **OPERATOR,
                "Idempotency-Key": "lab-import-0001",
                "Content-Type": "application/octet-stream",
            },
            content=fixtures.png_checkerboard(),
        ).json()
        assert client.get(f"/v1/assets/{lab_asset['id']}", headers=AGENT).status_code == 404


def test_unavailable_and_disabled_models_are_503(tmp_path) -> None:
    declared = [
        {
            "id": "not-ready",
            "version": "1",
            "name": "Not ready",
            "backend_id": "mock",
            "modality": "image",
            "installation": "missing",
            "availability": "unqualified",
            "mock": False,
            "input_schema": {"type": "object"},
            "resources": {"lane": "cpu", "peak_vram_mib": None, "timeout_seconds": 10},
            "output_formats": [],
            "license_url": None,
        }
    ]
    with core_app(tmp_path, config={"models": declared}) as (client, _container):
        response = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "unavailable-key-01"},
            json={
                "project_id": "demo",
                "model": {"id": "not-ready", "version": "1"},
                "parameters": {},
            },
        )
        assert response.status_code == 503
        assert response.json()["code"] == "MODEL_UNAVAILABLE"

    disabled = {"backends": {"mock": {"type": "mock", "enabled": False}}}
    (tmp_path / "disabled").mkdir(parents=True, exist_ok=True)
    with core_app(tmp_path / "disabled", config=disabled) as (client, _container):
        response = client.post(
            "/v1/jobs",
            headers={**OPERATOR, "Idempotency-Key": "disabled-key-01"},
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "x"},
            },
        )
        assert response.status_code == 503
