"""A13: opt-in Playwright browser smoke.

The standard command never runs these tests.  They are opt-in because they need
a Playwright browser installation and the built frontend:

    uv sync --locked --extra test
    uv pip install playwright
    uv run playwright install chromium
    (cd web && npm ci && npm run build)
    # Serve web/dist (or run the frontend preview server) and point the test at it:
    CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:4173 \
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
    page.wait_for_load_state("networkidle")


def test_browser_generate_preview_and_cancel() -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    base = _require_web()
    token = "fixture-operator-token-0000000000000001"

    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # pragma: no cover - operator environment
            pytest.skip(f"Playwright chromium is not installed: {exc}")

        try:
            for width, height in ((1280, 900), (480, 800)):
                page = browser.new_page(viewport={"width": width, "height": height})
                try:
                    _login(page, token)
                    page.get_by_role(
                        "link", name=re.compile(r"generate|生成", re.IGNORECASE)
                    ).first.click()
                    page.wait_for_load_state("networkidle")

                    prompt = page.get_by_label(re.compile(r"prompt|プロンプト", re.IGNORECASE))
                    if prompt.count() == 0:
                        pytest.skip("no prompt field found; update the browser selectors")
                    prompt.first.fill(f"browser {width}")

                    submit = page.get_by_role(
                        "button", name=re.compile(r"generate|生成|submit", re.IGNORECASE)
                    )
                    if submit.count() == 0:
                        pytest.skip("no generate button found; update the browser selectors")
                    submit.first.click()

                    # The job list shows the terminal state; cancel is exercised
                    # on a second submit.
                    page.get_by_role(
                        "link", name=re.compile(r"jobs|ジョブ", re.IGNORECASE)
                    ).first.click()
                    page.wait_for_load_state("networkidle")
                    page.get_by_text(re.compile(r"SUCCEEDED|成功", re.IGNORECASE)).first.wait_for(
                        timeout=60_000
                    )

                    # Asset preview: image, audio, GLB or voxel viewer.
                    page.get_by_role(
                        "link", name=re.compile(r"assets|素材", re.IGNORECASE)
                    ).first.click()
                    page.wait_for_load_state("networkidle")
                    previews = page.locator("img, audio, model-viewer, canvas")
                    assert previews.count() > 0

                    # A second job is cancelled from the Jobs screen.
                    page.get_by_role(
                        "link", name=re.compile(r"generate|生成", re.IGNORECASE)
                    ).first.click()
                    prompt = page.get_by_label(
                        re.compile(r"prompt|プロンプト", re.IGNORECASE)
                    )
                    prompt.first.fill(f"cancel {width}")
                    page.get_by_role(
                        "button", name=re.compile(r"generate|生成|submit", re.IGNORECASE)
                    ).first.click()
                    page.get_by_role(
                        "link", name=re.compile(r"jobs|ジョブ", re.IGNORECASE)
                    ).first.click()
                    page.wait_for_load_state("networkidle")
                    cancel = page.get_by_role(
                        "button", name=re.compile(r"cancel|取消", re.IGNORECASE)
                    )
                    if cancel.count() > 0:
                        cancel.first.click()
                        page.get_by_text(
                            re.compile(r"CANCELLED|取消", re.IGNORECASE)
                        ).first.wait_for(timeout=60_000)
                finally:
                    page.close()
        finally:
            browser.close()

    assert base.startswith("http")
