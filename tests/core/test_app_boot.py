"""A01/A02: application boot, authentication, sessions and catalogue shape."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from studio.app import create_app
from studio.core.config import FIXTURE_TOKENS
from tests.core.conftest import assert_schema


def test_unauthenticated_error_shape(make_client) -> None:
    with make_client() as client:
        response = client.get("/v1/projects")
        assert response.status_code == 401
        body = response.json()
        assert body["code"] == "UNAUTHENTICATED"
        assert body["request_id"]
        assert response.headers["www-authenticate"] == "Bearer"
        assert_schema("Error", body)


def test_operator_login_sets_strict_cookie(make_client) -> None:
    with make_client() as client:
        response = client.post("/v1/session", json={"token": FIXTURE_TOKENS["operator"]})
        assert response.status_code == 200
        assert_schema("Session", response.json())
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "Path=/v1" in cookie
        assert response.json()["role"] == "operator"

        projects = client.get("/v1/projects")
        assert projects.status_code == 200
        page = projects.json()
        assert_schema("ProjectPage", page)
        assert page["items"] == [{"id": "demo", "name": "Demo Project"}]
        assert page["next_cursor"] is None


def test_agent_token_cannot_create_session(make_client) -> None:
    with make_client() as client:
        response = client.post("/v1/session", json={"token": FIXTURE_TOKENS["bot"]})
        assert response.status_code == 401
        assert response.json()["code"] == "UNAUTHENTICATED"


def test_bearer_agent_sees_only_its_projects(make_client, agent_headers) -> None:
    with make_client() as client:
        response = client.get("/v1/projects", headers=agent_headers)
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == ["demo"]


def test_bearer_cannot_delete_session(make_client, operator_headers) -> None:
    with make_client() as client:
        response = client.delete("/v1/session", headers=operator_headers)
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"


def test_cookie_session_delete_revokes(make_client) -> None:
    with make_client() as client:
        login = client.post("/v1/session", json={"token": FIXTURE_TOKENS["operator"]})
        assert login.status_code == 200
        assert client.get("/v1/session").status_code == 200
        assert client.delete("/v1/session").status_code == 204
        assert client.get("/v1/session").status_code == 401


def test_gpu_and_catalogue_shapes(make_client, operator_headers) -> None:
    with make_client() as client:
        gpu = client.get("/v1/gpu", headers=operator_headers)
        assert gpu.status_code == 200
        assert_schema("Gpu", gpu.json())
        assert gpu.json()["simulated"] is True

        models = client.get("/v1/models", headers=operator_headers)
        assert models.status_code == 200
        assert_schema("ModelPage", models.json())

        backends = client.get("/v1/backends", headers=operator_headers)
        assert backends.status_code == 200
        assert_schema("BackendPage", backends.json())


def test_unknown_model_is_404(make_client, operator_headers) -> None:
    with make_client() as client:
        response = client.get("/v1/models/mock-image/1", headers=operator_headers)
        assert response.status_code == 404
        assert_schema("Error", response.json())


def test_invalid_modality_is_422(make_client, operator_headers) -> None:
    with make_client() as client:
        response = client.get("/v1/models?modality=telepathy", headers=operator_headers)
        assert response.status_code == 422
        assert response.json()["code"] == "INVALID_INPUT"


def test_unknown_path_is_404_error(make_client) -> None:
    with make_client() as client:
        response = client.get("/v1/unknown")
        assert response.status_code == 404
        assert_schema("Error", response.json())


def test_session_validation_and_media_type(make_client) -> None:
    with make_client() as client:
        invalid = client.post("/v1/session", json={"token": "short"})
        assert invalid.status_code == 422
        assert_schema("Error", invalid.json())

        wrong_type = client.post(
            "/v1/session",
            content=b"token=abc",
            headers={"content-type": "text/plain"},
        )
        assert wrong_type.status_code == 415
        assert wrong_type.json()["code"] == "UNSUPPORTED_MEDIA"


def test_body_limit_rejects_declared_length(make_client) -> None:
    config = {
        "projects": [{"id": "demo", "name": "Demo"}],
        "limits": {"json_body_bytes": 32},
    }
    with make_client(config=config) as client:
        response = client.post(
            "/v1/session",
            content=b'{"token": "' + b"a" * 128 + b'"}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["code"] == "TOO_LARGE"


def test_login_rate_limit(make_client) -> None:
    with make_client() as client:
        for _ in range(10):
            assert client.post(
                "/v1/session", json={"token": FIXTURE_TOKENS["operator"]}
            ).status_code == 200
        limited = client.post("/v1/session", json={"token": FIXTURE_TOKENS["operator"]})
        assert limited.status_code == 429
        assert limited.json()["code"] == "RATE_LIMITED"
        assert int(limited.headers["retry-after"]) >= 1


def test_origin_required_for_configured_deployments(make_client) -> None:
    config = {
        "projects": [{"id": "demo", "name": "Demo"}],
        "auth": {"allowed_origins": ["http://127.0.0.1:5173"]},
    }
    with make_client(config=config) as client:
        missing = client.post("/v1/session", json={"token": FIXTURE_TOKENS["operator"]})
        assert missing.status_code == 403

        wrong = client.post(
            "/v1/session",
            json={"token": FIXTURE_TOKENS["operator"]},
            headers={"Origin": "http://evil.example"},
        )
        assert wrong.status_code == 403

        good = client.post(
            "/v1/session",
            json={"token": FIXTURE_TOKENS["operator"]},
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert good.status_code == 200
        assert client.get("/v1/session").status_code == 200

        # Cookie-authenticated state change without an Origin is rejected.
        assert client.delete("/v1/session").status_code == 403
        assert client.delete(
            "/v1/session", headers={"Origin": "http://127.0.0.1:5173"}
        ).status_code == 204


def test_unlisted_host_is_rejected(make_client) -> None:
    with make_client() as client:
        response = client.get("/v1/projects", headers={"Host": "unlisted.invalid"})
        assert response.status_code == 400
        assert response.json()["code"] == "INVALID_INPUT"


def test_shipped_config_allows_direct_same_origin_login(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=repo_root / "config" / "studio.yaml",
        profile="mock",
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/session",
            json={"token": FIXTURE_TOKENS["operator"]},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        assert response.status_code == 200
        assert client.get("/v1/projects").status_code == 200
