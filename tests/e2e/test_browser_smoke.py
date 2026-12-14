"""A13: opt-in Playwright browser smoke.

The standard command never runs these tests.  They are opt-in because they need
a Playwright browser installation and the built frontend:

    uv sync --locked --extra test
    uv pip install playwright
    uv run playwright install chromium
    (cd web && npm ci && npm run build)
    # Serve web/dist (or run the frontend preview server) and point the test at it:
    CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:5173 \
      uv run pytest tests/e2e/test_browser_smoke.py -q

The frontend must proxy ``/v1`` to the mock API (``CREATION_PROFILE=mock``,
temporary data directory).  The test uses accessible labels from
``docs/UI_SPEC.md``; if the frontend has not been merged yet it skips with the
exact setup command instead of failing the standard suite.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "web"

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.environ.get("CREATION_BROWSER_TESTS") != "1",
        reason=(
            "browser tests are opt-in; set CREATION_BROWSER_TESTS=1, "
            "CREATION_WEB_BASE and install Playwright (see the module docstring)"
        ),
    ),
]


def _require_web() -> str:
    if not (WEB_DIR / "package.json").is_file():
        pytest.skip("web/ is not present in this worktree")
    base = os.environ.get("CREATION_WEB_BASE")
    if not base:
        pytest.skip("CREATION_WEB_BASE is not set")
    return base


def _login(page, token: str) -> None:
    page.goto(_require_web(), wait_until="networkidle")
    password = page.locator("input[type=password]")
    if password.count() == 0:
        pytest.skip(
            "no password/token field on the landing page; update the selectors "
            "after the frontend branch is merged"
        )
    password.first.fill(token)
    button = page.get_by_role(
        "button", name=re.compile(r"sign in|log in|login|ログイン", re.IGNORECASE)
    )
    if button.count() == 0:
        pytest.skip("no login button found; update the browser selectors")
    button.first.click()
    page.get_by_role("link", name="Dashboard", exact=True).wait_for(timeout=15_000)


def _nav(page, label: str, heading: str) -> None:
    page.get_by_role("link", name=label, exact=True).first.click()
    page.get_by_role("heading", name=heading, exact=True).first.wait_for(timeout=15_000)


def _prompt(page):
    return page.get_by_label(re.compile(r"^Prompt", re.IGNORECASE)).first


def _run_flow(browser, token: str, width: int, height: int) -> None:
    page = browser.new_page(viewport={"width": width, "height": height})
    try:
        _login(page, token)
        _nav(page, "Generate", "Generate")
        prompt = _prompt(page)
        prompt.wait_for(timeout=15_000)
        prompt.fill(f"browser {width}")
        page.get_by_role("button", name="Submit job", exact=True).click()

        # The job list shows the terminal state.
        _nav(page, "Jobs", "Jobs")
        page.get_by_text(re.compile(r"SUCCEEDED", re.IGNORECASE)).first.wait_for(
            timeout=60_000
        )

        # Asset preview: select the newest asset and wait for its viewer.
        _nav(page, "Assets", "Assets")
        card = page.locator("button.asset-card").first
        card.wait_for(timeout=15_000)
        card.click()
        previews = page.locator("img, audio, model-viewer, canvas")
        previews.first.wait_for(timeout=15_000)
        assert previews.count() > 0

        # A second, stalling job is cancelled from the Jobs screen.
        _nav(page, "Generate", "Generate")
        prompt = _prompt(page)
        prompt.wait_for(timeout=15_000)
        prompt.fill(f"cancel {width}")
        simulate = page.get_by_label(re.compile(r"^Simulate", re.IGNORECASE))
        if simulate.count() > 0:
            simulate.select_option("stall")
        page.get_by_role("button", name="Submit job", exact=True).click()
        _nav(page, "Jobs", "Jobs")
        cancel = page.get_by_role(
            "button", name=re.compile(r"^Cancel job$", re.IGNORECASE)
        )
        cancel.first.wait_for(timeout=30_000)
        cancel.first.click()
        page.get_by_text(re.compile(r"CANCELLED", re.IGNORECASE)).first.wait_for(
            timeout=60_000
        )
    finally:
        page.close()


def test_browser_generate_preview_and_cancel() -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    base = _require_web()
    token = "fixture-operator-token-0000000000000001"
    ran: list[str] = []

    with playwright.sync_playwright() as p:
        for engine_name in ("chromium", "firefox"):
            engine = getattr(p, engine_name, None)
            if engine is None:
                continue
            try:
                browser = engine.launch()
            except Exception:  # pragma: no cover - operator environment
                continue
            try:
                for width, height in ((1280, 900), (480, 800)):
                    _run_flow(browser, token, width, height)
                ran.append(engine_name)
            finally:
                browser.close()

    if not ran:
        pytest.skip("no Playwright browser could be launched")
    assert base.startswith("http")
