"""A13/CS-19: opt-in Playwright evidence for both engines and both viewports.

The standard suite never runs these tests.  They are opt-in because they need
Playwright and the built frontend:

    uv pip install playwright
    uv run playwright install chromium firefox
    (cd web && npm ci && npm run build)
    CREATION_BROWSER_TESTS=1 uv run --no-sync pytest tests/e2e/test_browser_smoke.py -q

When ``CREATION_BROWSER_TESTS=1`` the test **requires both Chromium and
Firefox**.  A launch failure is a test failure, not a skip.  Each engine and
viewport is a separate pytest case so the report names the exact combination.

The flow captures the job id from the browser's own ``POST /v1/jobs`` response,
polls that id over REST, and opens the returned asset id directly.  Assertions
are therefore bound to the flow's ids instead of "the first card":

* PNG: ``naturalWidth > 0`` after decode.
* WAV/OGG: ``currentTime`` advances after ``play()``.
* GLB: ``model-viewer`` reports ``loaded`` and a drag changes ``getCameraOrbit``.
* Voxel: the WebGL canvas has a real, non-uniform rendered screenshot.
* Progress: the stalling job shows a progressbar before cancellation.
* Cancel: the same job reaches ``CANCELLED`` with no artifacts.
"""

from __future__ import annotations

import os
import re
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from studio.app import create_app
from tests.integration.support import (
    OPERATOR,
    base_config,
    write_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "web"
TOKEN = OPERATOR["Authorization"].split()[1]

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.environ.get("CREATION_BROWSER_TESTS") != "1",
        reason=(
            "browser tests are opt-in; set CREATION_BROWSER_TESTS=1 "
            "(Playwright and a built web/dist are required)"
        ),
    ),
]


# ---------------------------------------------------------------------------
# Local application server serving the built SPA from the same origin
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def web_base(tmp_path_factory: pytest.TempPathFactory) -> str:
    configured = os.environ.get("CREATION_WEB_BASE")
    if configured:
        return configured.rstrip("/")
    if not (WEB_DIR / "package.json").is_file():
        pytest.fail("web/ is missing; this worktree cannot run the A13 browser suite")
    if not (WEB_DIR / "dist" / "index.html").is_file():
        pytest.fail("web/dist is missing; run `(cd web && npm ci && npm run build)` first")
    root = tmp_path_factory.mktemp("browser")
    config = base_config(
        limits={
            "generate_per_minute": 1000,
            "import_per_minute": 1000,
            "queue_total": 512,
            "queue_per_principal": 256,
        }
    )
    config_path = write_config(root / "studio.yaml", config)
    app = create_app(data_dir=root / "data", config_path=config_path, profile="mock")
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        pytest.fail("the local web/API server did not start")
    port = int(server.servers[0].sockets[0].getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    yield base
    server.should_exit = True
    thread.join(timeout=20)


def _playwright():
    try:
        from playwright import sync_api
    except ImportError:  # pragma: no cover - operator environment
        pytest.fail(
            "CREATION_BROWSER_TESTS=1 requires Playwright in the local venv: "
            "uv pip install playwright"
        )
    return sync_api.sync_playwright()


def _launch(playwright, engine_name: str):
    engine = getattr(playwright, engine_name, None)
    if engine is None:  # pragma: no cover - operator environment
        pytest.fail(f"Playwright has no {engine_name} engine")
    try:
        if engine_name == "chromium":
            return engine.launch(
                headless=True,
                args=[
                    "--autoplay-policy=no-user-gesture-required",
                    "--use-gl=angle",
                    "--use-angle=swiftshader",
                    "--enable-unsafe-swiftshader",
                    "--disable-dev-shm-usage",
                ],
            )
        return engine.launch(
            headless=True,
            firefox_user_prefs={
                "media.autoplay.default": 0,
                "media.autoplay.blocking_policy": 0,
                "media.autoplay.block-webaudio": False,
                "webgl.disabled": False,
                "webgl.force-enabled": True,
                "layers.acceleration.force-enabled": True,
            },
        )
    except Exception as exc:  # noqa: BLE001 - launch errors are operator diagnostics
        pytest.fail(f"Playwright {engine_name} could not launch: {exc}")


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------
def _login(page, base: str) -> None:
    page.goto(base, wait_until="networkidle")
    password = page.locator("input[type=password]")
    if password.count() == 0:
        pytest.fail("the login form did not render an operator-token field")
    password.first.fill(TOKEN)
    page.get_by_role(
        "button", name=re.compile(r"sign in|log in|login|ログイン", re.IGNORECASE)
    ).first.click()
    page.get_by_role("link", name="Dashboard", exact=True).wait_for(timeout=20_000)


def _nav(page, label: str, heading: str) -> None:
    page.get_by_role("link", name=label, exact=True).first.click()
    page.get_by_role("heading", name=heading, exact=True).first.wait_for(timeout=20_000)


def _api(base: str, path: str) -> httpx.Response:
    return httpx.get(f"{base}{path}", headers=OPERATOR, timeout=20)


def _wait_job(base: str, job_id: str, states: tuple[str, ...]) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    document: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = _api(base, f"/v1/jobs/{job_id}")
        assert response.status_code == 200, response.text
        document = response.json()
        if document["state"] in states:
            return document
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not reach {states}; last={document}")


def _submit(page, base: str, model: str, prompt: str, simulate: str = "ok") -> dict[str, Any]:
    page.goto(
        f"{base}/generate?model={model}&version=1",
        wait_until="networkidle",
    )
    page.get_by_role("heading", name="Generate", exact=True).wait_for(timeout=20_000)
    selector = page.locator("#generate-model")
    selector.wait_for(timeout=20_000)
    if selector.input_value() != model:
        selector.select_option(model)
    page.locator("#generate-modality").wait_for(timeout=20_000)

    prompt_field = page.get_by_label(re.compile(r"^Prompt", re.IGNORECASE)).first
    prompt_field.wait_for(timeout=20_000)
    prompt_field.fill(prompt)
    if simulate != "ok":
        page.get_by_label(re.compile(r"^Simulate", re.IGNORECASE)).select_option(simulate)

    submit = page.get_by_role("button", name="Submit job", exact=True)
    submit.wait_for(timeout=20_000)
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.rstrip("/").endswith("/v1/jobs")
        )
    ) as caught:
        submit.click()
    response = caught.value
    assert response.status == 202, response.text()
    job = response.json()
    assert job["id"], job
    # The UI binds its accepted notice to the same id.
    page.locator(f'a[href="/jobs?job={job["id"]}"]').wait_for(timeout=20_000)
    return job


def _open_job(page, base: str, job_id: str) -> dict[str, Any]:
    page.goto(f"{base}/jobs?job={job_id}", wait_until="networkidle")
    page.get_by_role("heading", name="Jobs", exact=True).wait_for(timeout=20_000)
    card = page.locator('li[aria-current="true"]')
    card.wait_for(timeout=20_000)
    document = _wait_job(base, job_id, ("SUCCEEDED",))
    card.get_by_text(re.compile(r"^SUCCEEDED$", re.IGNORECASE)).wait_for(timeout=60_000)
    # The highlighted card must link to the exact asset ids returned by REST,
    # not merely to whatever card happens to be first.
    for asset_id in document["artifact_ids"]:
        card.locator(f'a[href="/assets?asset={asset_id}"]').first.wait_for(timeout=60_000)
    return document


def _asset(page, base: str, asset_id: str) -> dict[str, Any]:
    response = _api(base, f"/v1/assets/{asset_id}")
    assert response.status_code == 200, response.text
    document = response.json()
    page.goto(f"{base}/assets?asset={asset_id}", wait_until="networkidle")
    page.get_by_role("heading", name="Assets", exact=True).wait_for(timeout=20_000)
    page.get_by_text(document["filename"], exact=True).first.wait_for(timeout=20_000)
    page.get_by_text(asset_id, exact=True).first.wait_for(timeout=20_000)
    return document


def _assert_png(page, document: dict[str, Any]) -> None:
    image = page.locator(f'img[alt="Preview of {document["filename"]}"]')
    image.wait_for(state="attached", timeout=20_000)
    # A lazy image has no intrinsic size before it loads, so Playwright can
    # report it as hidden until the browser has decoded it.  Scroll it into the
    # viewport and wait for the decoded dimensions instead.
    image.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.wait_for_function(
        "(element) => element.complete && element.naturalWidth > 0",
        arg=image.element_handle(),
        timeout=30_000,
    )
    assert int(image.evaluate("element => element.naturalWidth")) > 0


def _assert_audio(page, base: str) -> None:
    audio = page.locator("audio")
    audio.wait_for(state="attached", timeout=20_000)
    audio.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.wait_for_function("(element) => element.readyState >= 1", arg=audio.element_handle())
    audio.evaluate("async (element) => { element.muted = true; await element.play(); }")
    deadline = time.monotonic() + 20
    current = 0.0
    while time.monotonic() < deadline:
        current = float(audio.evaluate("element => element.currentTime"))
        if current > 0:
            break
        time.sleep(0.05)
    assert current > 0, "audio currentTime did not advance after play()"


def _assert_glb_orbit(page) -> None:
    viewer = page.locator("model-viewer")
    viewer.wait_for(timeout=30_000)
    # model-viewer is lazy: it only starts the GLB request once the element is
    # in the viewport.  The audit's first attempts failed for the same reason.
    viewer.scroll_into_view_if_needed()
    page.wait_for_timeout(500)
    page.wait_for_function(
        "(element) => element.loaded === true", arg=viewer.element_handle(), timeout=60_000
    )
    before = viewer.evaluate(
        "element => { const orbit = element.getCameraOrbit();"
        " return {theta: orbit.theta, phi: orbit.phi, radius: orbit.radius}; }"
    )
    box = viewer.bounding_box()
    assert box is not None
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2
    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(start_x + 90, start_y + 30, steps=12)
    page.mouse.up()
    deadline = time.monotonic() + 20
    after = before
    while time.monotonic() < deadline:
        after = viewer.evaluate(
            "element => { const orbit = element.getCameraOrbit();"
            " return {theta: orbit.theta, phi: orbit.phi, radius: orbit.radius}; }"
        )
        if (
            abs(after["theta"] - before["theta"]) > 1e-4
            or abs(after["phi"] - before["phi"]) > 1e-4
            or abs(after["radius"] - before["radius"]) > 1e-4
        ):
            break
        time.sleep(0.05)
    assert (
        abs(after["theta"] - before["theta"]) > 1e-4
        or abs(after["phi"] - before["phi"]) > 1e-4
        or abs(after["radius"] - before["radius"]) > 1e-4
    ), (before, after)


def _png_pixels(data: bytes) -> tuple[int, int, list[tuple[int, int, int]]]:
    """Decode an 8-bit RGB/RGBA PNG (Playwright screenshots)."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position = 8
    width = height = depth = color_type = 0
    compressed = bytearray()
    while position + 12 <= len(data):
        (length,) = struct.unpack(">I", data[position : position + 4])
        tag = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        if tag == b"IHDR":
            width, height, depth, color_type = struct.unpack(">IIBB", body[:10])
        elif tag == b"IDAT":
            compressed.extend(body)
        elif tag == b"IEND":
            break
        position += 12 + length
    assert depth == 8 and color_type in (2, 6), (depth, color_type)
    channels = 4 if color_type == 6 else 3
    raw = zlib.decompress(bytes(compressed))
    stride = width * channels
    previous = bytearray(stride)
    pixels: list[tuple[int, int, int]] = []
    offset = 0
    for _row in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset : offset + stride])
        offset += stride
        if filter_type == 0:
            pass
        elif filter_type == 1:
            for index in range(channels, stride):
                line[index] = (line[index] + line[index - channels]) & 0xFF
        elif filter_type == 2:
            for index in range(stride):
                line[index] = (line[index] + previous[index]) & 0xFF
        elif filter_type == 3:
            for index in range(stride):
                left = line[index - channels] if index >= channels else 0
                line[index] = (line[index] + ((left + previous[index]) // 2)) & 0xFF
        elif filter_type == 4:
            for index in range(stride):
                left = line[index - channels] if index >= channels else 0
                up = previous[index]
                up_left = previous[index - channels] if index >= channels else 0
                estimate = left + up - up_left
                pa = abs(estimate - left)
                pb = abs(estimate - up)
                pc = abs(estimate - up_left)
                predictor = left if pa <= pb and pa <= pc else (up if pb <= pc else up_left)
                line[index] = (line[index] + predictor) & 0xFF
        else:  # pragma: no cover - malformed screenshot
            raise AssertionError(f"unknown PNG filter {filter_type}")
        for index in range(0, stride, channels * 4):
            pixels.append((line[index], line[index + 1], line[index + 2]))
        previous = line
    return width, height, pixels


def _assert_voxel_canvas(page) -> None:
    canvas = page.locator("canvas.voxel-viewer__canvas")
    canvas.wait_for(timeout=30_000)
    canvas.scroll_into_view_if_needed()
    page.wait_for_function(
        "(element) => element.width > 0 && element.height > 0",
        arg=canvas.element_handle(),
        timeout=30_000,
    )
    # Let the requestAnimationFrame loop draw at least one frame.
    page.wait_for_timeout(250)
    screenshot = canvas.screenshot()
    width, height, pixels = _png_pixels(screenshot)
    assert width > 0 and height > 0
    colors = set(pixels)
    assert len(colors) >= 3, f"the voxel canvas rendered only {len(colors)} colours"
    luminance = [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in pixels]
    assert max(luminance) - min(luminance) > 20, "the voxel canvas looks uniform"


def _assert_viewer(page, base: str, document: dict[str, Any]) -> None:
    format_name = document["format"]
    if format_name == "png":
        _assert_png(page, document)
    elif format_name in ("wav", "ogg"):
        _assert_audio(page, base)
    elif format_name == "glb":
        _assert_glb_orbit(page)
    elif format_name == "voxel-json":
        _assert_voxel_canvas(page)
    else:  # pragma: no cover - the mock suite only emits these four formats
        pytest.fail(f"unexpected mock artifact format {format_name}")


def _ogg_fixture() -> bytes:
    # The Backends suite owns the embedded decodable Ogg Vorbis fixture.  It is
    # test data only; importing it keeps one source of truth for valid OGG.
    from tests.backends.audio_fixtures import ogg_vorbis_fixture

    return ogg_vorbis_fixture()


def _run_flow(browser, base: str, width: int, height: int) -> None:
    page = browser.new_page(viewport={"width": width, "height": height})
    page.set_default_timeout(20_000)
    try:
        _login(page, base)
        for model in ("mock-image", "mock-audio", "mock-mesh", "mock-voxel"):
            job = _submit(
                page,
                base,
                model,
                f"browser {model} {width}x{height} {time.time_ns()}",
            )
            finished = _open_job(page, base, job["id"])
            assert finished["state"] == "SUCCEEDED", finished
            assert finished["artifact_ids"], finished
            document = _asset(page, base, finished["artifact_ids"][0])
            _assert_viewer(page, base, document)

        # A real OGG import (the mock image/audio models only produce WAV).
        ogg = _ogg_fixture()
        imported = httpx.post(
            f"{base}/v1/assets",
            params={"project_id": "demo", "filename": "browser.ogg"},
            headers={
                **OPERATOR,
                "Idempotency-Key": f"browser-ogg-{width}-{height}-{time.time_ns()}",
            },
            content=ogg,
            timeout=30,
        )
        assert imported.status_code == 201, imported.text
        ogg_asset = imported.json()
        assert ogg_asset["media_type"] == "audio/ogg"
        _asset(page, base, ogg_asset["id"])
        _assert_audio(page, base)

        # Progress and cancellation on the same captured job id.
        cancel_job = _submit(
            page,
            base,
            "mock-image",
            f"cancel {width}x{height} {time.time_ns()}",
            simulate="stall",
        )
        page.goto(f"{base}/jobs?job={cancel_job['id']}", wait_until="networkidle")
        page.get_by_role("heading", name="Jobs", exact=True).wait_for(timeout=20_000)
        card = page.locator('li[aria-current="true"]')
        card.wait_for(timeout=20_000)
        progress = card.locator('[role="progressbar"]')
        progress.first.wait_for(timeout=20_000)
        assert progress.first.is_visible()
        cancel = card.get_by_role("button", name=re.compile(r"^Cancel job$", re.IGNORECASE))
        cancel.wait_for(timeout=20_000)
        cancel.click()
        card.get_by_text(re.compile(r"^CANCELLED$", re.IGNORECASE)).wait_for(timeout=60_000)
        final = _wait_job(base, cancel_job["id"], ("CANCELLED",))
        assert final["state"] == "CANCELLED"
        assert final["artifact_ids"] == []
    finally:
        page.close()


@pytest.mark.parametrize("engine_name", ["chromium", "firefox"])
@pytest.mark.parametrize("viewport", [(1280, 900), (480, 800)], ids=["1280x900", "480x800"])
def test_browser_flow_both_engines_and_viewports(
    web_base: str, engine_name: str, viewport: tuple[int, int]
) -> None:
    width, height = viewport
    with _playwright() as playwright:
        browser = _launch(playwright, engine_name)
        try:
            _run_flow(browser, web_base, width, height)
        finally:
            browser.close()
