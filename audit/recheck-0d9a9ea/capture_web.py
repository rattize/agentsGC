"""Check shared REST/MCP/Web assets and capture them using a local mock store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from tests.e2e import test_browser_smoke as smoke
from tests.e2e.test_mcp_stdio import _assert_success, _poll_job, _token_file, mcp
from tests.integration.support import AGENT


def _inspect_diagnostics(page) -> None:
    smoke._nav(page, "Models & Backends", "Models & Backends")
    page.get_by_role("rowheader").filter(has_text="mock-image").wait_for()
    backend = page.get_by_role("row").filter(has=page.get_by_role("rowheader", name="mock", exact=True))
    backend.get_by_text("enabled", exact=True).wait_for()
    smoke._nav(page, "GPU", "GPU")
    page.get_by_text("Simulated", exact=True).wait_for()
    with page.expect_response(lambda result: result.url.endswith("/v1/gpu")) as refreshed:
        page.get_by_role("button", name="Refresh now").click()
    assert refreshed.value.status == 200 and refreshed.value.json()["simulated"] is True
    print("Web catalogue shows mock diagnostics and GPU refresh reports simulated state")


def _capture(browser, base: str, client, output: Path, target: tuple[str, int, int, str]) -> None:
    engine, width, height, model = target
    page = browser.new_page(viewport={"width": width, "height": height})
    page.set_default_timeout(15_000)
    page.route(
        "**/*",
        lambda route: route.continue_() if route.request.url.startswith(f"{base}/") else route.abort(),
    )
    smoke._login(page, base)
    if model == "mock-image":
        _inspect_diagnostics(page)
        job = _assert_success(
            client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": model, "version": "1"},
                    "parameters": {"prompt": "Creation Studio audit fixture"},
                    "idempotency_key": "audit-agent-browser-image",
                },
            ),
            "submit_job",
        )
        assert _poll_job(client, job["id"])["state"] == "SUCCEEDED"
    else:
        job = smoke._submit(page, base, model, "Creation Studio audit fixture")
    finished = smoke._open_job(page, base, job["id"])
    assert finished["state"] == "SUCCEEDED"
    asset = smoke._asset(page, base, finished["artifact_ids"][0])
    readback = _assert_success(client.call_tool("get_asset", {"asset_id": asset["id"]}), "get_asset")
    assert readback == asset
    exported = _assert_success(
        client.call_tool("export_asset", {"asset_id": asset["id"]}), "export_asset"
    )
    content = smoke._api(base, exported["download_url"])
    assert content.status_code == 200
    assert len(content.content) == asset["bytes"] == exported["bytes"]
    assert hashlib.sha256(content.content).hexdigest() == asset["sha256"] == exported["sha256"]
    smoke._assert_viewer(page, base, asset)
    filename = output / f"{engine}-{model}-{width}x{height}.png"
    page.screenshot(path=filename)
    print(f"REST/MCP bytes and metadata match, rendered in Web: {filename.name}")


def main() -> None:
    os.environ.pop("CREATION_WEB_BASE", None)
    output = Path(__file__).resolve().parent / "screenshots"
    output.mkdir(exist_ok=True)
    targets = (
        ("chromium", 1280, 900, "mock-image"),
        ("firefox", 480, 800, "mock-voxel"),
    )
    with TemporaryDirectory(prefix="creation-audit-web-") as scratch, smoke._playwright() as pw:
        server = smoke.web_base.__wrapped__(SimpleNamespace(mktemp=lambda name: Path(scratch) / name))
        base = next(server)
        try:
            token = _token_file(Path(scratch), AGENT["Authorization"].split()[1], "agent-token")
            with mcp(base, token) as client:
                initialized = client.initialize()
                assert initialized.get("serverInfo")
                for target in targets:
                    browser = smoke._launch(pw, target[0])
                    try:
                        _capture(browser, base, client, output, target)
                    finally:
                        browser.close()
        finally:
            next(server, None)


if __name__ == "__main__":
    main()
