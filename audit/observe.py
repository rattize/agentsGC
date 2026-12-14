"""Audit diagnostics. Run from the repository root with python -m audit.observe."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import wave
import zlib
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import yaml
from fastapi.testclient import TestClient
from playwright.sync_api import TimeoutError as BrowserTimeout
from playwright.sync_api import sync_playwright

from studio.app import create_app
from studio.backends.stable_audio import StableAudioAdapter
from studio.contracts.runtime import ArtifactCandidate, RuntimeFault
from studio.runtime.units import FakeUnitController, UnitError
from tests.backends.test_stable_audio_http import TOKEN, Upstream
from tests.e2e.test_browser_smoke import _run_flow
from tests.e2e.test_mcp_stdio import _token_file, mcp
from tests.integration.support import FIXTURE_TOKENS, assert_contract, base_config, write_config
from tests.runtime.conftest import fake_plan, make_harness, noop_emit

ROOT = Path(__file__).resolve().parents[1]
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"}
MODELS = {"image": "mock-image", "audio": "mock-audio", "mesh": "mock-mesh", "voxel": "mock-voxel"}


@contextmanager
def server(scratch, *, data=None, config=None, original_http_policy=False):
    scratch.mkdir(exist_ok=True)
    data = data or scratch / "data"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        base = "http://127.0.0.1:" + str(listener.getsockname()[1])
        settings = config or base_config(runtime={"lock_path": str(scratch / "gpu.lock")})
        if not original_http_policy:
            settings["auth"]["allowed_origins"] = [base]
            settings["allowed_hosts"] = ["127.0.0.1"]
        config_path = write_config(scratch / "studio.yaml", settings)
        env = {
            **os.environ,
            "CREATION_PROFILE": "mock",
            "CREATION_CONFIG": str(config_path),
            "CREATION_DATA_DIR": str(data),
            "CUDA_VISIBLE_DEVICES": "",
        }
        with (scratch / "server.log").open("wb") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "studio.app:app",
                    "--fd",
                    str(listener.fileno()),
                    "--log-level",
                    "warning",
                    "--no-access-log",
                ],
                pass_fds=(listener.fileno(),),
                env=env,
                cwd=ROOT,
                stdout=log,
                stderr=log,
            )
            try:
                with httpx.Client(
                    base_url=base,
                    trust_env=False,
                    timeout=2,
                    headers={"Authorization": "Bearer " + FIXTURE_TOKENS["operator"]},
                ) as api:
                    for _ in range(200):
                        try:
                            if api.get("/v1/projects").status_code == 200:
                                break
                        except httpx.TransportError:
                            pass
                        assert process.poll() is None, "audit API child exited"
                        time.sleep(0.025)
                    else:
                        raise AssertionError("audit API child did not start")
                    yield api, base, process
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(5)


def payload(model, mode="ok"):
    return {
        "project_id": "demo",
        "model": {"id": model, "version": "1"},
        "parameters": {"prompt": "Audit fixture", "seed": 42, "simulate": mode},
    }


def submit(api, key, mode="ok"):
    response = api.post(
        "/v1/jobs", json=payload("mock-image", mode), headers={"Idempotency-Key": key}
    )
    assert response.status_code == 202, response.status_code
    job = response.json()
    assert response.headers["location"] == "/v1/jobs/" + job["id"]
    return job


def poll(api, job, states=TERMINAL):
    for _ in range(400):
        new = api.get("/v1/jobs/" + job["id"]).raise_for_status().json()
        if new["state"] in states:
            return new
        time.sleep(0.025)
    raise AssertionError(f"state {new['state']} did not reach {sorted(states)}")


def verify_bytes(kind, data):
    if kind == "image":
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        last, decoded, offset = b"", bytearray(), 8
        while offset < len(data):
            size, name = struct.unpack_from(">I4s", data, offset)
            body = data[offset + 8 : offset + 8 + size]
            assert zlib.crc32(name + body) == struct.unpack_from(">I", data, offset + 8 + size)[0]
            if name == b"IHDR":
                width, height = struct.unpack_from(">II", body)
                assert width > 0 and height > 0
            if name == b"IDAT":
                decoded.extend(body)
            offset += size + 12
            last = name
        assert last == b"IEND" and offset == len(data) and zlib.decompress(decoded)
    if kind == "audio":
        with wave.open(io.BytesIO(data)) as audio:
            assert audio.getsampwidth() == 2 and audio.getnchannels() == 1
            assert audio.getframerate() > 0 and any(audio.readframes(audio.getnframes()))
    if kind == "mesh":
        assert struct.unpack_from("<4sII", data) == (b"glTF", 2, len(data))
        size, chunk = struct.unpack_from("<I4s", data, 12)
        assert chunk == b"JSON"
        gltf = json.loads(data[20 : 20 + size])
        length, chunk = struct.unpack_from("<I4s", data, 20 + size)
        assert chunk == b"BIN\x00" and length + size + 28 == len(data)
        assert gltf["meshes"][0]["primitives"] and gltf["buffers"][0]["byteLength"] <= length
    if kind == "voxel":
        voxel = json.loads(data)
        assert_contract("Voxel", voxel)
        cells = voxel["cells"]
        assert cells and len({tuple(cell[:3]) for cell in cells}) == len(cells)
        assert all(
            all(0 <= cell[i] < voxel["dimensions"][i] for i in range(3))
            and 0 <= cell[3] < len(voxel["palette"])
            for cell in cells
        )


def workflow(scratch, screenshots):
    with server(scratch) as (api, base, _):
        assert api.get("/v1/backends").json()["items"][0]["health"] == "ok"
        with mcp(base, _token_file(scratch, FIXTURE_TOKENS["bot"])) as client:
            version = client.initialize()["protocolVersion"]
            tool_names = {tool["name"] for tool in client.tools()}
            expected = json.loads((ROOT / "contracts/interfaces/mcp-tools.json").read_text())
            assert tool_names == expected.keys()

            def call(name, **arguments):
                result = client.call_tool(name, arguments)
                assert not result.get("isError"), (name, result.get("structuredContent"))
                return client.structured(result)

            ids = {}
            for kind, model in MODELS.items():
                model_data = call("get_model", model_id=model, version="1")
                assert model_data == api.get(f"/v1/models/{model}/1").raise_for_status().json()
                assert "prompt" in model_data["input_schema"]["properties"]
                job = call("submit_job", **payload(model), idempotency_key=f"workflow-{kind}-001")
                assert job["state"] == "QUEUED" and job["principal_id"] == "bot"
                completed = poll(api, job)
                assert completed["state"] == "SUCCEEDED"
                assert completed == call("get_job", job_id=job["id"])
                asset_id = completed["artifact_ids"][0]
                ids[kind] = asset_id
                inspected = call("inspect_asset", asset_id=asset_id, inline_image=True)
                if kind in {"image", "audio"}:
                    inline = client.call_tool(
                        "inspect_asset", {"asset_id": asset_id, "inline_image": True}
                    )
                    has_png = any(item.get("type") == "image" for item in inline["content"])
                    print(
                        f"{kind}: inline PNG={has_png}, previews={[p['kind'] for p in inspected['previews']]}"
                    )
                exported = call("export_asset", asset_id=asset_id)
                downloaded = api.get(exported["download_url"]).raise_for_status()
                verify_bytes(kind, downloaded.content)
                assert len(downloaded.content) == exported["bytes"]
                assert hashlib.sha256(downloaded.content).hexdigest() == exported["sha256"]
                assert inspected["asset_id"] == asset_id
                print(
                    f"{kind}: MCP/REST {completed['state']}, {exported['media_type']}, {exported['bytes']} bytes"
                )
            stalled = call(
                "submit_job", **payload("mock-image", "stall"), idempotency_key="workflow-stall-01"
            )
            running = poll(api, stalled, {"RUNNING"})
            progress = call("get_job", job_id=running["id"])["progress"]
            assert progress["stage"] and progress["percent"] is not None
            client.assert_protocol_only()
            call("cancel_job", job_id=running["id"])
            assert poll(api, running)["state"] == "CANCELLED"
            print(
                f"MCP {version}, {len(tool_names)} tools, stall RUNNING progress {progress}, cancelled"
            )

        os.environ["CREATION_WEB_BASE"] = base
        with sync_playwright() as browsers:
            for engine in ("chromium", "firefox"):
                args = ["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
                browser = getattr(browsers, engine).launch(
                    **({"args": args} if engine == "chromium" else {})
                )
                with browser:
                    for width, height in ((1280, 900), (480, 800)):
                        try:
                            _run_flow(browser, FIXTURE_TOKENS["operator"], width, height)
                        except BrowserTimeout:
                            outcome = "timed out"
                        else:
                            outcome = "passed"
                        print(
                            f"{engine} {browser.version} {width}x{height}: repository browser flow {outcome}"
                        )
                    page = browser.new_page(viewport={"width": 1280, "height": 900})
                    # Keep browser activity local even if a viewer tries to fetch a dependency.
                    page.route(
                        "**/*",
                        lambda route: (
                            route.continue_()
                            if route.request.url.startswith(base + "/")
                            else route.abort()
                        ),
                    )
                    page.goto(base)
                    page.locator("input[type=password]").fill(FIXTURE_TOKENS["operator"])
                    page.get_by_role("button", name="Sign in").click()
                    page.get_by_role("link", name="Dashboard", exact=True).wait_for()
                    for kind, asset_id in ids.items():
                        page.goto(f"{base}/assets?asset={asset_id}")
                        page.get_by_text(asset_id, exact=True).wait_for()
                        page.locator(".viewer").first.scroll_into_view_if_needed()
                        locator = {
                            "image": ".viewer img",
                            "audio": ".viewer audio",
                            "mesh": ".viewer model-viewer",
                            "voxel": ".viewer canvas",
                        }[kind]
                        if kind in {"image", "audio"}:
                            ready = (
                                "e.complete && e.naturalWidth > 0"
                                if kind == "image"
                                else "e.readyState >= 1 && e.duration > 0"
                            )
                            page.wait_for_function(
                                f"() => Array.from(document.querySelectorAll('{locator}')).some(e => {ready})"
                            )
                            if kind == "audio":
                                page.locator(locator).evaluate(
                                    "e => { e.muted = true; return e.play(); }"
                                )
                                page.wait_for_function(
                                    "document.querySelector('.viewer audio').currentTime > 0"
                                )
                            result = "decoded" if kind == "image" else "played"
                        elif kind == "mesh":
                            try:
                                page.wait_for_function(
                                    "document.querySelector('model-viewer')?.loaded === true",
                                    timeout=6000,
                                )
                                viewer = page.locator(locator)
                                before = viewer.evaluate("e => e.getCameraOrbit().toString()")
                                box = viewer.bounding_box()
                                x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                                page.mouse.move(x, y)
                                page.mouse.down()
                                page.mouse.move(x + 100, y + 30, steps=10)
                                page.mouse.up()
                                page.wait_for_function(
                                    "v => document.querySelector('model-viewer').getCameraOrbit().toString() !== v",
                                    arg=before,
                                )
                                result = "loaded, camera orbit changed"
                            except BrowserTimeout:
                                loaded = page.locator(locator).evaluate_all(
                                    "es => es.some(e => e.loaded)"
                                )
                                result = f"viewer loaded={loaded}, orbit unverified"
                        else:
                            try:
                                page.locator(locator).wait_for(timeout=6000)
                                result = "canvas rendered"
                            except BrowserTimeout:
                                result = "viewer fallback"
                        print(f"{engine}: shared {kind} {result}")
                        if screenshots and engine == "chromium":
                            page.screenshot(path=screenshots / f"chromium-{kind}.png")
                    for label in ("Models & Backends", "GPU", "Settings"):
                        page.get_by_role("link", name=label, exact=True).click()
                        print(f"{engine}: navigated {label}")


def restart(scratch):
    with server(scratch) as (api, _, process):
        good = poll(api, submit(api, "restart-complete"))
        assert good["state"] == "SUCCEEDED"
        first = poll(api, submit(api, "restart-stall-01", "stall"), {"RUNNING"})
        second = poll(api, submit(api, "restart-stall-02", "stall"), {"RUNNING"})
        queued = submit(api, "restart-queued")
        assert api.get("/v1/jobs/" + queued["id"]).json()["state"] == "QUEUED"
        process.kill()
        process.wait(10)
    with server(scratch) as (api, _, _):
        for job in (first, second):
            current = poll(api, job)
            assert current["state"] == "INTERRUPTED" and current["error"]["code"] == "RESTARTED"
        assert poll(api, queued)["state"] == "SUCCEEDED"
        assert poll(api, good) == good
        print(
            "SIGKILL audit child: 2 RUNNING -> INTERRUPTED/RESTARTED, QUEUED resumed, SUCCEEDED preserved"
        )


def observe_core(scratch):
    with server(scratch) as (api, _, _):
        good = poll(api, submit(api, "core-png-good"))
        assert good["state"] == "SUCCEEDED"
        aid = good["artifact_ids"][0]
        data = scratch / "data"
        url = f"/v1/assets/{aid}/content"
        png = api.get(url).raise_for_status().content
        response = api.post(
            "/v1/assets",
            params={"project_id": "demo", "filename": "incomplete.png"},
            content=png[:33],
            headers={
                "Content-Type": "application/octet-stream",
                "Idempotency-Key": "truncated-png",
            },
        )
        print(f"header-only PNG import: {response.status_code}")
        with sqlite3.connect(data / "studio.db") as db:
            key = db.execute("SELECT storage_key FROM assets WHERE id=?", (aid,)).fetchone()[0]
        path = data / "objects" / key[:2] / key
        path.write_bytes(b"fixture corruption")
        response = api.get(url)
        print(f"corrupt registered object: {response.status_code}, bytes {len(response.content)}")
        path.write_bytes(png)
        print(
            f"tombstone response: {api.delete('/v1/assets/' + aid).status_code}, file remains {path.exists()}"
        )
        first = poll(api, submit(api, "second-core-stall", "stall"), {"RUNNING"})
        settings = base_config(runtime={"lock_path": str(scratch / "gpu.lock")})
        with server(scratch / "duplicate", data=data, config=settings) as (duplicate, _, _):
            print(
                f"same-store 2nd Core: served projects, live job became {poll(duplicate, first)['state']}"
            )
    with server(scratch) as (api, _, _):
        print(f"tombstoned file remains after restart: {path.exists()}")
    shipped = yaml.safe_load((ROOT / "config/studio.yaml").read_text())
    with server(scratch / "default", config=shipped, original_http_policy=True) as (api, origin, _):
        login = api.post(
            "/v1/session", json={"token": FIXTURE_TOKENS["operator"]}, headers={"Origin": origin}
        )
        host = api.get("/v1/projects", headers={"Host": "unlisted.invalid"})
        print(
            f"shipped mock config: direct same-origin browser login={login.status_code}, unlisted Host={host.status_code}"
        )


async def observe_runtime(scratch):
    harness = make_harness(scratch)
    await harness.start()
    try:
        plan = fake_plan()
        await harness.runtime.execute(plan, noop_emit)
        harness.observer.fail(10)
        await harness.runtime.finish(plan.fence, keep_warm=False)
        print(
            f"cleanup with observer unavailable: returned success; state {(await harness.status())['state']}"
        )
    finally:
        await harness.runtime.close()

    class StartedThenError(FakeUnitController):
        def start(self):
            super().start()
            raise UnitError("fixture start acknowledgement lost")

    unit = StartedThenError()
    harness = make_harness(scratch, unit=unit)
    await harness.start()
    try:
        plan = fake_plan()
        try:
            await harness.runtime.execute(plan, noop_emit)
        except RuntimeFault as fault:
            await harness.runtime.finish(plan.fence, keep_warm=False)
            print(
                f"unit start failure after activation: {fault.code}, active={unit.is_active()}, "
                f"stop_calls={len(unit.stop_calls)}, next admission={await harness.runtime.admit(plan)}"
            )
    finally:
        await harness.runtime.close()
    print(f"fixture unit still active after close: {unit.is_active()}")

    harness = await make_harness(scratch).start()
    try:
        first = fake_plan()
        await harness.runtime.execute(first, noop_emit)
        await harness.runtime.finish(first.fence, keep_warm=True)
        harness.advance(61)
        same_key = fake_plan(fence="after-idle-expiry")
        assert await harness.runtime.admit(same_key) is None
        await harness.runtime.execute(same_key, noop_emit)
        print(
            f"admit after elapsed idle deadline before next tick: starts={harness.unit.start_calls}, stops={len(harness.unit.stop_calls)}"
        )
    finally:
        await harness.runtime.close()


async def observe_audio(scratch):
    upstream = Upstream()
    upstream.health_max_duration = 3
    token = _token_file(scratch, TOKEN, "upstream-token")

    def fixture(request):
        if request.url.path == "/models":
            return httpx.Response(200, json={"models": []})
        return upstream(request)

    adapter = StableAudioAdapter(
        "stable-audio",
        {
            "enabled": True,
            "base_url": "http://127.0.0.1:9",
            "token_file": str(token),
            "availability": "ready",
            "peak_vram_mib": 1024,
        },
        transport=httpx.MockTransport(fixture),
    )
    try:
        status = await adapter.health()
        document = adapter.describe()[0]
        maximum = document["input_schema"]["properties"]["duration"]["maximum"]
        print(
            f"Stable Audio fixture with no cached model rows and duration=3: health={status}, availability={document['availability']}, advertised max={maximum}"
        )
    finally:
        await adapter.aclose()


def observe_changed_queue(scratch):
    with server(scratch) as (api, _, process):
        for idx in (1, 2):
            poll(api, submit(api, f"change-stall-0{idx}", "stall"), {"RUNNING"})
        queued = submit(api, "changed-queue-01")
        assert api.get("/v1/jobs/" + queued["id"]).json()["state"] == "QUEUED"
        process.kill()
        process.wait(10)
    changed = base_config(
        runtime={"lock_path": str(scratch / "gpu.lock")},
        models=[{"id": "mock-image", "timeout_seconds": 17}],
    )
    with server(scratch, config=changed) as (api, _, _):
        assert api.get("/v1/models/mock-image/1").json()["resources"]["timeout_seconds"] == 17
        print(f"queued job started with changed model definition: {poll(api, queued)['state']}")


def observe_publication(scratch):
    config = base_config(
        runtime={"lock_path": str(scratch / "gpu.lock")},
        models=[{"id": "mock-image", "timeout_seconds": 1}],
    )
    app = create_app(
        data_dir=scratch / "data",
        config_path=write_config(scratch / "studio.yaml", config),
        profile="mock",
    )
    container = app.state.container
    load_visible = threading.Event()
    allow_running = threading.Event()

    async def invalid_artifact(plan, emit):
        from studio.contracts.runtime import Progress, Result

        await emit(Progress("LOADING", "fixture load", None))
        load_visible.set()
        await asyncio.to_thread(allow_running.wait, 0.5)
        await emit(Progress("RUNNING", "fixture", 10.0))
        (plan.staging / "invalid.png").write_bytes(b"audit fixture bytes")
        candidate = ArtifactCandidate(
            "invalid.png", "source", "png", "image/png", None, (), {"bytes": 999}
        )
        return Result([candidate], None, None, {})

    async def delay_commit(job_id, fence):
        await asyncio.sleep(1.1)

    container.adapters["mock"].run = invalid_artifact
    container.dispatcher._before_commit = delay_commit
    with TestClient(app, headers={"Authorization": "Bearer " + FIXTURE_TOKENS["operator"]}) as api:
        job = submit(api, "audit-invalid-output")
        assert load_visible.wait(3)
        public = api.get("/v1/jobs/" + job["id"]).raise_for_status().json()
        print(f"LOADING emitted while mocked load is held: REST state={public['state']}")
        allow_running.set()
        completed = poll(api, job)
        print(f"mislabeled adapter bytes after 1.1s commit barrier on 1s job: {completed['state']}")
        if completed["artifact_ids"]:
            info = api.get("/v1/assets/" + completed["artifact_ids"][0] + "/inspection").json()
            print(f"inspection bytes from untrusted adapter metadata: {info['metadata']['bytes']}")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="creation-audit-") as directory:
        path = Path(directory)
        mode = sys.argv[1]
        if mode == "workflow":
            workflow(path, Path(sys.argv[2]) if len(sys.argv) > 2 else None)
        elif mode == "restart":
            restart(path)
        elif mode == "core":
            observe_core(path)
        elif mode == "runtime":
            asyncio.run(observe_runtime(path))
        elif mode == "audio":
            asyncio.run(observe_audio(path))
        elif mode == "changed-queue":
            observe_changed_queue(path)
        elif mode == "publication":
            observe_publication(path)
        else:
            raise SystemExit(
                "Use workflow, restart, core, runtime, audio, changed-queue or publication"
            )
