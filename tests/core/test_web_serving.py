"""Same-origin serving of the built browser client."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from studio.app import create_app
from studio.core.config import FIXTURE_TOKENS


def _dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>studio</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('studio')", encoding="utf-8")
    return dist


def test_serves_spa_and_assets_without_shadowing_the_api(tmp_path, monkeypatch) -> None:
    dist = _dist(tmp_path)
    monkeypatch.setenv("CREATION_WEB_DIST", str(dist))
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=tmp_path / "missing.yaml",
        profile="mock",
    )
    headers = {"Authorization": f"Bearer {FIXTURE_TOKENS['operator']}"}
    with TestClient(app) as client:
        assert client.get("/").text == "<html><body>studio</body></html>"
        assert client.get("/jobs").text == "<html><body>studio</body></html>"
        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "studio" in asset.text

        api = client.get("/v1/projects", headers=headers)
        assert api.status_code == 200
        assert api.json()["items"][0]["id"] == "demo"

        unknown = client.get("/v1/does-not-exist", headers=headers)
        assert unknown.status_code == 404
        assert unknown.headers["content-type"].startswith("application/json")
        assert unknown.json()["code"] == "NOT_FOUND"


def test_missing_dist_leaves_the_api_untouched(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CREATION_WEB_DIST", str(tmp_path / "absent"))
    app = create_app(
        data_dir=tmp_path / "data",
        config_path=tmp_path / "missing.yaml",
        profile="mock",
    )
    with TestClient(app) as client:
        assert client.get("/").status_code == 404
