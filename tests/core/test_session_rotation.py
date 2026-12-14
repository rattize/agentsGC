"""A02: rotating a principal token invalidates its existing sessions."""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from studio.app import create_app
from studio.core.config import token_digest

OLD_TOKEN = "old-operator-token-00000000000000001"
NEW_TOKEN = "new-operator-token-00000000000000002"


def _config(token: str) -> dict:
    return {
        "projects": [{"id": "demo", "name": "Demo"}],
        "auth": {
            "principals": [
                {
                    "id": "operator",
                    "role": "operator",
                    "scopes": ["read", "generate", "asset:write", "asset:delete", "session"],
                    "token_sha256": token_digest(token),
                    "projects": ["demo"],
                }
            ]
        },
    }


def test_rotated_token_revokes_session(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_path = tmp_path / "studio.yaml"
    config_path.write_text(yaml.safe_dump(_config(OLD_TOKEN)), encoding="utf-8")

    with TestClient(
        create_app(data_dir=data_dir, config_path=config_path, profile="mock")
    ) as client:
        login = client.post("/v1/session", json={"token": OLD_TOKEN})
        assert login.status_code == 200
        cookie = login.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        assert client.get("/v1/session").status_code == 200

    # Operator rotates the credential in the configuration file and restarts.
    config_path.write_text(yaml.safe_dump(_config(NEW_TOKEN)), encoding="utf-8")

    with TestClient(
        create_app(data_dir=data_dir, config_path=config_path, profile="mock")
    ) as client:
        stale = client.get("/v1/session", cookies={"studio_session": cookie})
        assert stale.status_code == 401
        assert stale.json()["code"] == "UNAUTHENTICATED"

        fresh = client.post("/v1/session", json={"token": NEW_TOKEN})
        assert fresh.status_code == 200
        assert client.get("/v1/session").status_code == 200

        old_token = client.post("/v1/session", json={"token": OLD_TOKEN})
        assert old_token.status_code == 401
