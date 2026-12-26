"""A14: MCP stdio smoke against a locally started mock API.

The MCP package is implemented on a parallel branch.  When it is absent this
module skips cleanly; after the MCP branch is merged the same test starts
``creation-mcp`` as a subprocess, speaks newline-delimited JSON-RPC over stdio
and drives a real mock job end to end.

Run (after the MCP branch is merged and its environment is synced)::

    uv sync --locked --extra test
    (cd mcp && uv sync --locked)
    uv run pytest tests/e2e/test_mcp_stdio.py -q
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import queue
import shutil
import struct
import subprocess
import threading
import time
import tomllib
import uuid
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from studio.api import fixtures
from studio.app import create_app
from tests.integration.native_audio_support import native_audio_http_server
from tests.integration.recheck_support import AUDIO_MODEL, audio_http_server
from tests.integration.support import (
    AGENT,
    OPERATOR,
    assert_contract,
    base_config,
    write_config,
)

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
INLINE_CAP = 512 * 1024

REPO_ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = REPO_ROOT / "mcp"
MCP_PRESENT = (MCP_DIR / "pyproject.toml").is_file()
CONTRACT_TOOLS = json.loads(
    (REPO_ROOT / "contracts" / "interfaces" / "mcp-tools.json").read_text(encoding="utf-8")
)

pytestmark = pytest.mark.skipif(
    not MCP_PRESENT,
    reason=(
        "mcp/pyproject.toml is absent; the MCP branch is merged after the "
        "integration QA branch.  The test is ready to run after merge."
    ),
)


# ---------------------------------------------------------------------------
# Local API server
# ---------------------------------------------------------------------------
@contextmanager
def api_server(tmp_path: Path, config: dict[str, Any] | None = None):
    config_path = write_config(tmp_path / "studio.yaml", config or base_config())
    app = create_app(data_dir=tmp_path / "data", config_path=config_path, profile="mock")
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
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "the mock API did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)


# ---------------------------------------------------------------------------
# MCP stdio client
# ---------------------------------------------------------------------------
def _script_name() -> str:
    data = tomllib.loads((MCP_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = data.get("project", {}).get("scripts", {})
    if "creation-mcp" in scripts:
        return "creation-mcp"
    if scripts:
        return next(iter(scripts))
    return "creation-mcp"


def _token_file(tmp_path: Path, token: str, name: str = "token") -> Path:
    path = tmp_path / name
    path.write_text(token, encoding="utf-8")
    path.chmod(0o600)
    return path


class McpClient:
    """Minimal JSON-RPC client for the MCP stdio transport."""

    def __init__(self, base_url: str, token_path: Path, *, timeout: float = 20.0) -> None:
        command = [
            "uv",
            "run",
            "--project",
            str(MCP_DIR),
            _script_name(),
        ]
        env = os.environ.copy()
        env.update(
            {
                "CREATION_API_BASE": base_url,
                "CREATION_TOKEN_FILE": str(token_path),
                "CREATION_TOKEN_PATH": str(token_path),
                "CREATION_API_TOKEN_FILE": str(token_path),
                "PYTHONUNBUFFERED": "1",
            }
        )
        self.process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.timeout = timeout
        self._next = 0
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.raw_lines: list[str] = []
        self.stderr_lines: list[str] = []
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_reader.start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr_lines.append(line)

    def _write(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.process.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next += 1
        request_id = self._next
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        self._write(message)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                line = self._lines.get(timeout=0.2)
            except queue.Empty:
                if self.process.poll() is not None:
                    break
                continue
            if line is None:
                break
            self.raw_lines.append(line)
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("id") == request_id:
                if "error" in payload:
                    raise AssertionError(f"MCP JSON-RPC error: {payload['error']}")
                return payload.get("result") or {}
        stderr = "".join(self.stderr_lines)
        raise AssertionError(
            f"MCP did not answer {method!r}; rc={self.process.poll()}; stderr={stderr[-2000:]}"
        )

    def initialize(self) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "integration-qa", "version": "1"},
            },
        )
        self.notify("notifications/initialized")
        return result

    def tools(self) -> list[dict[str, Any]]:
        result = self.request("tools/list", {})
        tools = result.get("tools")
        assert isinstance(tools, list), result
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        return result

    @staticmethod
    def structured(result: dict[str, Any]) -> Any:
        if isinstance(result.get("structuredContent"), (dict, list)):
            return result["structuredContent"]
        for item in result.get("content") or ():
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except (TypeError, ValueError):
                    return item["text"]
        return result

    def assert_protocol_only(self) -> None:
        assert self.raw_lines, "the MCP server wrote nothing to stdout"
        for line in self.raw_lines:
            if not line.strip():
                continue
            payload = json.loads(line)
            assert payload.get("jsonrpc") == "2.0", line

    def assert_no_fixture_exception(self) -> None:
        """A fixture NameError/import error must fail the test, not become a tool result."""
        stderr = "".join(self.stderr_lines)
        for marker in ("Traceback (most recent call last)", "NameError", "ModuleNotFoundError"):
            assert marker not in stderr, stderr[-4000:]
        for line in self.raw_lines:
            assert "NameError" not in line, line

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - cleanup
            self.process.kill()


def _error_code(result: dict[str, Any]) -> str | None:
    data = McpClient.structured(result)
    if isinstance(data, dict):
        if isinstance(data.get("code"), str):
            return data["code"]
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
    return None


def _assert_success(result: dict[str, Any], name: str) -> Any:
    assert result.get("isError") is not True, (name, result)
    data = McpClient.structured(result)
    if isinstance(data, dict):
        assert data.get("code") != "INTERNAL", (name, result)
    return data


def _image_blocks(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in result.get("content") or ()
        if isinstance(item, dict) and item.get("type") == "image"
    ]


def _decoded_images(result: dict[str, Any]) -> list[bytes]:
    images = _image_blocks(result)
    assert images, result
    return [base64.b64decode(item["data"]) for item in images]


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png_of_size(size: int) -> bytes:
    """Build a structurally valid PNG of exactly ``size`` bytes.

    A private text chunk carries the padding.  The Core validator checks every
    chunk CRC and requires a complete IDAT/IEND stream, so this is a real PNG,
    not a header with filler bytes.
    """
    base = fixtures.png_checkerboard()
    # base = signature + IHDR chunk + IDAT chunk + IEND chunk
    insert = size - len(base)
    data_length = insert - 12
    if data_length < 4:
        raise ValueError("requested PNG is smaller than the fixture")
    payload = _png_chunk(b"tEXt", b"pad\x00" + b"x" * (data_length - 4))
    assert len(payload) == insert
    marker = base.rindex(_png_chunk(b"IEND", b""))
    result = base[:marker] + payload + base[marker:]
    assert len(result) == size, (len(result), size)
    return result


def _import_png(base_url: str, data: bytes, key: str, filename: str) -> dict[str, Any]:
    response = httpx.post(
        f"{base_url}/v1/assets",
        params={"project_id": "demo", "filename": filename},
        headers={**OPERATOR, "Idempotency-Key": key},
        content=data,
        timeout=30,
    )
    assert response.status_code == 201, response.text
    return response.json()


@contextmanager
def mcp(base_url: str, token_path: Path):
    client = McpClient(base_url, token_path)
    try:
        yield client
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def _poll_job(client: McpClient, job_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    job = _assert_success(client.call_tool("get_job", {"job_id": job_id}), "get_job")
    while job.get("state") not in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
        assert time.monotonic() < deadline, job
        time.sleep(0.05)
        job = _assert_success(client.call_tool("get_job", {"job_id": job_id}), "get_job")
    return job


def test_mcp_stdio_round_trip(tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    types = json.loads(
        (REPO_ROOT / "contracts" / "schemas" / "types.json").read_text(encoding="utf-8")
    )
    with api_server(tmp_path) as base_url:  # noqa: SIM117 - readable setup
        with mcp(base_url, token_path) as client:
            initialized = client.initialize()
            assert initialized.get("serverInfo")
            assert "capabilities" in initialized

            tools = client.tools()
            names = [tool["name"] for tool in tools]
            assert len(names) == 12, names
            assert set(names) == set(CONTRACT_TOOLS), sorted(set(names) ^ set(CONTRACT_TOOLS))
            for tool in tools:
                assert tool.get("inputSchema", {}).get("type") == "object", tool["name"]

            projects = _assert_success(client.call_tool("list_projects", {}), "list_projects")
            assert_contract("ProjectPage", projects)
            assert projects["items"]

            gpu = _assert_success(client.call_tool("get_gpu_status", {}), "get_gpu_status")
            assert_contract("Gpu", gpu)

            models = _assert_success(client.call_tool("list_models", {}), "list_models")
            assert_contract("ModelPage", models)
            image_model = next(item for item in models["items"] if item["id"] == "mock-image")
            assert image_model["input_schema"] == types["$defs"]["MockParameters"]
            one_model = _assert_success(
                client.call_tool("get_model", {"model_id": "mock-image", "version": "1"}),
                "get_model",
            )
            assert_contract("Model", one_model)
            assert one_model["id"] == image_model["id"]
            assert one_model["input_schema"] == image_model["input_schema"]

            submitted = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "mcp round trip", "seed": 7},
                    "idempotency_key": "mcp-roundtrip-0001",
                },
            )
            job = _assert_success(submitted, "submit_job")
            assert isinstance(job, dict) and job.get("id"), submitted
            assert_contract("Job", job)
            job_id = job["id"]
            job = _poll_job(client, job_id)
            assert job["state"] == "SUCCEEDED", job
            assert_contract("Job", job)
            assert job["artifact_ids"]
            asset_id = job["artifact_ids"][0]

            jobs_page = _assert_success(
                client.call_tool("list_jobs", {"project_id": "demo"}), "list_jobs"
            )
            assert_contract("JobPage", jobs_page)
            assert any(item["id"] == job_id for item in jobs_page["items"])

            assets_page = _assert_success(
                client.call_tool("list_assets", {"project_id": "demo"}), "list_assets"
            )
            assert_contract("AssetPage", assets_page)
            assert any(item["id"] == asset_id for item in assets_page["items"])

            asset = _assert_success(
                client.call_tool("get_asset", {"asset_id": asset_id}), "get_asset"
            )
            assert_contract("Asset", asset)
            assert asset["id"] == asset_id

            inspection = _assert_success(
                client.call_tool("inspect_asset", {"asset_id": asset_id, "inline_image": True}),
                "inspect_asset",
            )
            assert_contract("Inspection", inspection)
            assert inspection.get("asset_id") == asset_id
            assert inspection.get("previews")

            exported = _assert_success(
                client.call_tool("export_asset", {"asset_id": asset_id}), "export_asset"
            )
            url_key = next((key for key in exported if "url" in key.lower()), None)
            assert url_key is not None, exported
            assert str(exported[url_key]).startswith("/v1/assets/")
            assert exported.get("media_type")
            assert exported.get("bytes", 0) > 0
            assert exported.get("sha256")

            # Audio: the waveform preview is a PNG and must be attached inline
            # even though its preview kind is "waveform", not "image".
            audio_job = _assert_success(
                client.call_tool(
                    "submit_job",
                    {
                        "project_id": "demo",
                        "model": {"id": "mock-audio", "version": "1"},
                        "parameters": {"prompt": "mcp waveform", "seed": 3},
                        "idempotency_key": "mcp-roundtrip-audio-01",
                    },
                ),
                "submit_job",
            )
            audio_job = _poll_job(client, audio_job["id"])
            assert audio_job["state"] == "SUCCEEDED", audio_job
            audio_asset = _assert_success(
                client.call_tool("get_asset", {"asset_id": audio_job["artifact_ids"][0]}),
                "get_asset",
            )
            assert audio_asset["media_type"] == "audio/wav"
            audio_inspection = _assert_success(
                client.call_tool(
                    "inspect_asset",
                    {
                        "asset_id": audio_asset["id"],
                        "inline_image": True,
                    },
                ),
                "inspect_asset",
            )
            assert_contract("Inspection", audio_inspection)
            assert any(
                preview.get("kind") == "waveform" for preview in audio_inspection["previews"]
            )
            waveform_images = _decoded_images(
                client.call_tool(
                    "inspect_asset",
                    {"asset_id": audio_asset["id"], "inline_image": True},
                )
            )
            assert len(waveform_images) == 1
            assert waveform_images[0].startswith(PNG_MAGIC)

            # Real 512 KiB cap: the exact body is attached, one byte over is not.
            exact = _png_of_size(INLINE_CAP)
            exact_asset = _import_png(base_url, exact, "mcp-cap-exact-01", "exact.png")
            exact_result = client.call_tool(
                "inspect_asset",
                {"asset_id": exact_asset["id"], "inline_image": True},
            )
            _assert_success(exact_result, "inspect_asset")
            exact_images = _decoded_images(exact_result)
            assert len(exact_images) == 1
            assert len(exact_images[0]) == INLINE_CAP
            assert exact_images[0].startswith(PNG_MAGIC)

            over = _png_of_size(INLINE_CAP + 1)
            over_asset = _import_png(base_url, over, "mcp-cap-over-01", "over.png")
            over_result = client.call_tool(
                "inspect_asset",
                {"asset_id": over_asset["id"], "inline_image": True},
            )
            _assert_success(over_result, "inspect_asset")
            assert _image_blocks(over_result) == []
            assert "512 KiB" in over_result["content"][0]["text"]

            cancel_target = _assert_success(
                client.call_tool(
                    "submit_job",
                    {
                        "project_id": "demo",
                        "model": {"id": "mock-image", "version": "1"},
                        "parameters": {
                            "prompt": "cancel me",
                            "seed": 1,
                            "simulate": "stall",
                        },
                        "idempotency_key": "mcp-roundtrip-0002",
                    },
                ),
                "submit_job",
            )
            cancelled = _assert_success(
                client.call_tool("cancel_job", {"job_id": cancel_target["id"]}),
                "cancel_job",
            )
            assert cancelled.get("state") in ("CANCELLING", "CANCELLED")
            deadline = time.monotonic() + 30
            while cancelled.get("state") != "CANCELLED" and time.monotonic() < deadline:
                time.sleep(0.05)
                cancelled = _assert_success(
                    client.call_tool("get_job", {"job_id": cancel_target["id"]}),
                    "get_job",
                )
            assert cancelled.get("state") == "CANCELLED"
            assert cancelled.get("artifact_ids") == []

            client.assert_protocol_only()
            client.assert_no_fixture_exception()


def test_mcp_error_parity(tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    operator_token = OPERATOR["Authorization"].split()[1]
    agent_token = AGENT["Authorization"].split()[1]

    # 401 — an invalid token file.
    with api_server(tmp_path / "unauth") as base_url:
        bad = _token_file(tmp_path / "unauth", "wrong-token-" + "0" * 32)
        with mcp(base_url, bad) as client:
            client.initialize()
            result = client.call_tool("list_projects", {})
            assert result.get("isError") is True
            assert _error_code(result) == "UNAUTHENTICATED"

    # 403 — an agent cannot cancel another principal's job.
    with api_server(tmp_path / "forbidden") as base_url:
        operator_job = httpx.post(
            f"{base_url}/v1/jobs",
            headers={
                "Authorization": f"Bearer {operator_token}",
                "Idempotency-Key": "mcp-parity-0001",
            },
            json={
                "project_id": "demo",
                "model": {"id": "mock-image", "version": "1"},
                "parameters": {"prompt": "operator", "seed": 1, "simulate": "stall"},
            },
            timeout=10,
        )
        assert operator_job.status_code == 202, operator_job.text
        job_id = operator_job.json()["id"]
        agent_file = _token_file(tmp_path / "forbidden", agent_token, "agent-token")
        with mcp(base_url, agent_file) as client:
            client.initialize()
            result = client.call_tool("cancel_job", {"job_id": job_id})
            assert result.get("isError") is True
            assert _error_code(result) == "FORBIDDEN"

    # 404, 409, 422 — operator token against one server.
    with api_server(tmp_path / "errors") as base_url:
        token_path = _token_file(tmp_path / "errors", operator_token)
        with mcp(base_url, token_path) as client:
            client.initialize()
            missing = client.call_tool("get_job", {"job_id": str(uuid.uuid4())})
            assert missing.get("isError") is True
            assert _error_code(missing) == "NOT_FOUND"

            first = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "one", "seed": 1},
                    "idempotency_key": "mcp-parity-0002",
                },
            )
            assert first.get("isError") is not True
            conflict = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "two", "seed": 1},
                    "idempotency_key": "mcp-parity-0002",
                },
            )
            assert conflict.get("isError") is True
            assert _error_code(conflict) == "IDEMPOTENCY_CONFLICT"

            invalid = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"seed": 1},
                    "idempotency_key": "mcp-parity-0003",
                },
            )
            assert invalid.get("isError") is True
            assert _error_code(invalid) == "INVALID_INPUT"

    # 429 — one generate request per minute.
    limited = base_config(limits={"generate_per_minute": 1})
    with api_server(tmp_path / "limited", limited) as base_url:
        token_path = _token_file(tmp_path / "limited", operator_token)
        with mcp(base_url, token_path) as client:
            client.initialize()
            first = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "one", "seed": 1},
                    "idempotency_key": "mcp-parity-0004",
                },
            )
            assert first.get("isError") is not True
            limited_result = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "two", "seed": 1},
                    "idempotency_key": "mcp-parity-0005",
                },
            )
            assert limited_result.get("isError") is True
            assert _error_code(limited_result) == "RATE_LIMITED"

    # 503 — a registered but disabled backend.
    disabled = base_config()
    disabled["profiles"]["mock"]["backends"]["stable-audio"] = {
        "type": "stable-audio",
        "enabled": False,
        "base_url": "http://127.0.0.1:9",
    }
    with api_server(tmp_path / "disabled", disabled) as base_url:
        token_path = _token_file(tmp_path / "disabled", operator_token)
        with mcp(base_url, token_path) as client:
            client.initialize()
            unavailable = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "stable-audio", "version": "1"},
                    "parameters": {"prompt": "chime"},
                    "idempotency_key": "mcp-parity-0006",
                },
            )
            assert unavailable.get("isError") is True
            assert _error_code(unavailable) == "MODEL_UNAVAILABLE"


def test_mcp_reports_the_qualified_maximum_after_a_failed_generation(
    tmp_path: Path,
) -> None:
    """T04: a failed generate after a qualified load is still advertised.

    The first 1 s job qualifies the service (health + catalogue + a successful
    load) and then the upstream generate fails.  The observed 3 s maximum must
    still reach REST and the real stdio MCP ``get_model``, a 4 s request must be
    rejected with the same ``INVALID_INPUT`` error on both surfaces, and reading
    the capability must not add a probe, unit start or generate POST.
    """

    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with audio_http_server(tmp_path) as server:
        server.upstream.fail_generate = True
        with mcp(server.base_url, token_path) as client:
            client.initialize()
            before = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert before["input_schema"]["properties"]["duration"]["maximum"] == 30.0

            submitted = httpx.post(
                f"{server.base_url}/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "t04-mcp-failed-generate"},
                json={
                    "project_id": "demo",
                    "model": {"id": AUDIO_MODEL, "version": "1"},
                    "parameters": {"prompt": "t04 mcp", "duration": 1},
                },
                timeout=30,
            )
            assert submitted.status_code == 202, submitted.text
            job_id = submitted.json()["id"]
            deadline = time.monotonic() + 30
            job = submitted.json()
            while job["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            ):
                assert time.monotonic() < deadline, job
                time.sleep(0.05)
                job = httpx.get(
                    f"{server.base_url}/v1/jobs/{job_id}",
                    headers=OPERATOR,
                    timeout=30,
                ).json()
            assert job["state"] == "FAILED", job
            assert job["error"]["code"] == "UPSTREAM_ERROR"
            assert job["artifact_ids"] == []

            rest = httpx.get(
                f"{server.base_url}/v1/models/{AUDIO_MODEL}/1",
                headers=OPERATOR,
                timeout=30,
            )
            assert rest.status_code == 200, rest.text
            mcp_model = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert mcp_model == rest.json()
            duration = mcp_model["input_schema"]["properties"]["duration"]
            assert duration["maximum"] == 3.0
            assert duration["default"] == 3.0
            assert duration["minimum"] <= duration["default"] <= duration["maximum"]

            # The same over-limit request is rejected on both surfaces.
            rest_four = httpx.post(
                f"{server.base_url}/v1/jobs",
                headers={**OPERATOR, "Idempotency-Key": "t04-mcp-over-limit-rest"},
                json={
                    "project_id": "demo",
                    "model": {"id": AUDIO_MODEL, "version": "1"},
                    "parameters": {"prompt": "too long", "duration": 4},
                },
                timeout=30,
            )
            assert rest_four.status_code == 422, rest_four.text
            assert rest_four.json()["code"] == "INVALID_INPUT"
            mcp_four = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": AUDIO_MODEL, "version": "1"},
                    "parameters": {"prompt": "too long", "duration": 4},
                    "idempotency_key": "t04-mcp-over-limit-mcp",
                },
            )
            assert mcp_four.get("isError") is True, mcp_four
            assert _error_code(mcp_four) == "INVALID_INPUT"

            # No extra probe, load or generate was caused by reading/publishing.
            paths = [request.url.path for request in server.upstream.requests]
            assert paths.count("/models/load") == 1
            assert paths.count("/audio/generate") == 1
            assert server.unit.start_calls == 1
            requests_after_job = len(server.upstream.requests)
            again = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert again == mcp_model
            assert len(server.upstream.requests) == requests_after_job


def test_mcp_get_model_publishes_the_observed_audio_maximum(tmp_path: Path) -> None:
    """S06: a successful managed load reaches REST and MCP immediately.

    The API is the real application with the real Stable Audio adapter, a fake
    dedicated unit and a MockTransport upstream.  The stdio MCP server is the
    real subprocess; ``get_model`` returns the REST document verbatim, so the
    observed 3 s maximum/default must be visible over both surfaces without a
    diagnostic ``GET /v1/backends``.
    """

    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with audio_http_server(tmp_path) as server:
        with mcp(server.base_url, token_path) as client:
            client.initialize()
            before = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert before["input_schema"]["properties"]["duration"]["maximum"] == 30.0

            submitted = httpx.post(
                f"{server.base_url}/v1/jobs",
                headers={
                    **OPERATOR,
                    "Idempotency-Key": "s06-mcp-observed-capability",
                },
                json={
                    "project_id": "demo",
                    "model": {"id": AUDIO_MODEL, "version": "1"},
                    "parameters": {"prompt": "mcp observed capability", "duration": 1},
                },
                timeout=30,
            )
            assert submitted.status_code == 202, submitted.text
            job_id = submitted.json()["id"]
            deadline = time.monotonic() + 30
            job = submitted.json()
            while job["state"] not in (
                "SUCCEEDED",
                "FAILED",
                "CANCELLED",
                "INTERRUPTED",
            ):
                assert time.monotonic() < deadline, job
                time.sleep(0.05)
                job = httpx.get(
                    f"{server.base_url}/v1/jobs/{job_id}",
                    headers=OPERATOR,
                    timeout=30,
                ).json()
            assert job["state"] == "SUCCEEDED", job

            rest = httpx.get(
                f"{server.base_url}/v1/models/{AUDIO_MODEL}/1",
                headers=OPERATOR,
                timeout=30,
            )
            assert rest.status_code == 200, rest.text
            mcp_model = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert mcp_model == rest.json()
            duration = mcp_model["input_schema"]["properties"]["duration"]
            assert duration["maximum"] == 3.0
            assert duration["default"] == 3.0
            assert duration["minimum"] <= duration["default"] <= duration["maximum"]

            # Reading the capability over MCP does not probe the backend.
            requests_after_job = len(server.upstream.requests)
            again = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert again == mcp_model
            assert len(server.upstream.requests) == requests_after_job


# ---------------------------------------------------------------------------
# U04 — a degraded re-probe cannot widen the qualified bound over REST or MCP
# ---------------------------------------------------------------------------
def _rest_model(base_url: str) -> dict[str, Any]:
    response = httpx.get(
        f"{base_url}/v1/models/{AUDIO_MODEL}/1", headers=OPERATOR, timeout=30
    )
    assert response.status_code == 200, response.text
    return response.json()


def _post_audio(base_url: str, key: str, *, duration: float):
    return httpx.post(
        f"{base_url}/v1/jobs",
        headers={**OPERATOR, "Idempotency-Key": key},
        json={
            "project_id": "demo",
            "model": {"id": AUDIO_MODEL, "version": "1"},
            "parameters": {"prompt": "recheck4 mcp", "duration": duration},
        },
        timeout=30,
    )


def _poll_rest_job(base_url: str, job_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    job: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = httpx.get(
            f"{base_url}/v1/jobs/{job_id}", headers=OPERATOR, timeout=30
        )
        assert response.status_code == 200, response.text
        job = response.json()
        if job["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish; last={job}")


def test_mcp_keeps_the_qualified_bound_when_a_reprobe_is_degraded(
    tmp_path: Path,
) -> None:
    """Qualify 3 s, then health 20 s + catalogue 503: REST and MCP stay 3/3."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with audio_http_server(tmp_path) as server:
        # A real managed load qualifies the service's observed 3 s bound.
        submitted = _post_audio(server.base_url, "u04-mcp-qualify", duration=1)
        assert submitted.status_code == 202, submitted.text
        job = _poll_rest_job(server.base_url, submitted.json()["id"])
        assert job["state"] == "SUCCEEDED", job
        rest = _rest_model(server.base_url)
        assert (
            rest["input_schema"]["properties"]["duration"]["maximum"],
            rest["input_schema"]["properties"]["duration"]["default"],
        ) == (3.0, 3.0)
        assert server.unit.start_calls == 1

        healthy_four = _post_audio(server.base_url, "u04-mcp-healthy-4s", duration=4)
        assert healthy_four.status_code == 422, healthy_four.text
        assert healthy_four.json()["code"] == "INVALID_INPUT"

        # /health now reports 20 s but the catalogue is 503.
        transport = server.adapter.client._transport
        respond = transport.handler
        failing = {"catalogue": True}

        def reply(request: httpx.Request) -> httpx.Response:
            if failing["catalogue"] and request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
            return respond(request)

        transport.handler = reply
        server.upstream.max_duration = 20
        diagnostic = httpx.get(f"{server.base_url}/v1/backends", headers=OPERATOR, timeout=30)
        assert diagnostic.status_code == 200, diagnostic.text
        degraded_rest = _rest_model(server.base_url)
        assert (
            degraded_rest["input_schema"]["properties"]["duration"]["maximum"],
            degraded_rest["input_schema"]["properties"]["duration"]["default"],
        ) == (3.0, 3.0)

        with mcp(server.base_url, token_path) as client:
            client.initialize()
            requests_before = len(server.upstream.requests)
            degraded_mcp = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert degraded_mcp == degraded_rest
            duration = degraded_mcp["input_schema"]["properties"]["duration"]
            assert (duration["maximum"], duration["default"]) == (3.0, 3.0)
            # Reading the capability is a local registry read: no probe.
            assert len(server.upstream.requests) == requests_before

            rejected = _post_audio(
                server.base_url, "u04-mcp-degraded-4s", duration=4
            )
            assert rejected.status_code == 503, rejected.text
            assert rejected.json()["code"] == "MODEL_UNAVAILABLE"
            assert server.unit.start_calls == 1
            paths = [request.url.path for request in server.upstream.requests]
            assert paths.count("/models/load") == 1
            assert paths.count("/audio/generate") == 1

            # A fully ok re-probe publishes the observed 20 s together.
            failing["catalogue"] = False
            diagnostic = httpx.get(
                f"{server.base_url}/v1/backends", headers=OPERATOR, timeout=30
            )
            assert diagnostic.status_code == 200, diagnostic.text
            published_rest = _rest_model(server.base_url)
            published_duration = published_rest["input_schema"]["properties"][
                "duration"
            ]
            assert (published_duration["maximum"], published_duration["default"]) == (
                20.0,
                10.0,
            )
            published_mcp = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert published_mcp == published_rest
            published_duration = published_mcp["input_schema"]["properties"]["duration"]
            assert (published_duration["maximum"], published_duration["default"]) == (
                20.0,
                10.0,
            )
            assert server.unit.start_calls == 1

            # Four seconds is accepted only once the wider bound is qualified.
            accepted = _post_audio(
                server.base_url, "u04-mcp-qualified-4s", duration=4
            )
            assert accepted.status_code == 202, accepted.text
            accepted_job = _poll_rest_job(server.base_url, accepted.json()["id"])
            assert accepted_job["state"] == "SUCCEEDED", accepted_job


def test_mcp_reports_the_configured_bound_after_a_failed_load(tmp_path: Path) -> None:
    """A failed load keeps 30 s unqualified over REST and the real stdio MCP."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with audio_http_server(tmp_path) as server:
        server.upstream.fail_load = True
        with mcp(server.base_url, token_path) as client:
            client.initialize()
            before = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert before["input_schema"]["properties"]["duration"]["maximum"] == 30.0

            submitted = _post_audio(server.base_url, "u04-mcp-failed-load", duration=1)
            assert submitted.status_code == 202, submitted.text
            job = _poll_rest_job(server.base_url, submitted.json()["id"])
            assert job["state"] == "FAILED", job
            assert job["error"]["code"] == "UPSTREAM_ERROR"
            assert job["artifact_ids"] == []

            rest = _rest_model(server.base_url)
            duration = rest["input_schema"]["properties"]["duration"]
            assert (duration["maximum"], duration["default"]) == (30.0, 10.0)
            mcp_model = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                ),
                "get_model",
            )
            assert mcp_model == rest
            duration = mcp_model["input_schema"]["properties"]["duration"]
            assert (duration["maximum"], duration["default"]) == (30.0, 10.0)
            assert server.adapter.qualified is False

            paths = [request.url.path for request in server.upstream.requests]
            assert "/audio/generate" not in paths
            accepted = _post_audio(
                server.base_url, "u04-mcp-unqualified-4s", duration=4
            )
            assert accepted.status_code == 202, accepted.text
            assert server.unit.start_calls == 1


# ---------------------------------------------------------------------------
# V06 — a successful load qualifies only its own probe; REST and MCP agree
# ---------------------------------------------------------------------------
def test_mcp_parity_while_a_successful_load_and_a_degraded_probe_overlap(
    tmp_path: Path,
) -> None:
    """V06: the load's 3 s snapshot is qualified; the 20 s probe is not."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with audio_http_server(tmp_path) as server:
        loading = threading.Event()
        release_load = threading.Event()
        failing = {"catalogue": False}
        transport = server.adapter.client._transport
        respond = transport.handler

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/models/load":
                # The load's readiness probe already observed 3 s; only the
                # concurrent diagnostic sees the 20 s / 503 degradation.
                failing["catalogue"] = True
                server.upstream.max_duration = 20
                loading.set()
                await asyncio.to_thread(release_load.wait, 20)
            if failing["catalogue"] and request.url.path == "/models":
                return httpx.Response(503, json={"detail": "catalogue unavailable"})
            return respond(request)

        transport.handler = handler
        try:
            submitted = _post_audio(server.base_url, "v06-mcp-overlap", duration=1)
            assert submitted.status_code == 202, submitted.text
            deadline = time.monotonic() + 10
            while not loading.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert loading.is_set(), "the load POST was never held"

            diagnostic = httpx.get(
                f"{server.base_url}/v1/backends", headers=OPERATOR, timeout=30
            )
            assert diagnostic.status_code == 200, diagnostic.text
            assert server.adapter.last_health is not None
            assert server.adapter.last_health["max_duration"] == 20
            assert server.adapter.last_health["qualified"] is False

            rest_before = _rest_model(server.base_url)
            with mcp(server.base_url, token_path) as client:
                client.initialize()
                mcp_before = _assert_success(
                    client.call_tool(
                        "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                    ),
                    "get_model",
                )
                assert mcp_before == rest_before
                assert (
                    mcp_before["input_schema"]["properties"]["duration"]["maximum"]
                    == 30.0
                )

                release_load.set()
                job = _poll_rest_job(server.base_url, submitted.json()["id"])
                assert job["state"] == "SUCCEEDED", job
                assert job["artifact_ids"]
                assert server.adapter.qualified is True
                assert server.adapter.last_health["max_duration"] == 20
                assert server.adapter.last_health["qualified"] is False

                requests_before = len(server.upstream.requests)
                starts_before = server.unit.start_calls
                rest_after = _rest_model(server.base_url)
                mcp_after = _assert_success(
                    client.call_tool(
                        "get_model", {"model_id": AUDIO_MODEL, "version": "1"}
                    ),
                    "get_model",
                )
                assert mcp_after == rest_after
                duration = mcp_after["input_schema"]["properties"]["duration"]
                assert (duration["maximum"], duration["default"]) == (3.0, 3.0)
                assert len(server.upstream.requests) == requests_before
                assert server.unit.start_calls == starts_before
                paths = [request.url.path for request in server.upstream.requests]
                assert paths.count("/models/load") == 1
        finally:
            release_load.set()


def test_mcp_native_inspection_carries_local_digest_provenance(tmp_path: Path) -> None:
    """A16-D02: real stdio MCP sees native local-SHA provenance and bounds."""

    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with native_audio_http_server(tmp_path) as server:
        with mcp(server.base_url, token_path) as client:
            client.initialize()
            submitted = _assert_success(
                client.call_tool(
                    "submit_job",
                    {
                        "project_id": "demo",
                        "model": {"id": "stable-audio", "version": "1"},
                        "parameters": {
                            "prompt": "\t  mcp native inspection  \n",
                            "duration": 1,
                        },
                        "idempotency_key": "a16-d02-mcp-native-01",
                    },
                ),
                "submit_job",
            )
            job = _poll_job(client, submitted["id"])
            assert job["state"] == "SUCCEEDED", job
            assert job["artifact_ids"]
            asset = _assert_success(
                client.call_tool("get_asset", {"asset_id": job["artifact_ids"][0]}),
                "get_asset",
            )
            assert asset["model_revision"] == (
                "d4d3579395a8ac0df4ab13b5b1d7138ce7290f81"
            )
            # A16-D03: normalized prompt and upstream-resolved seed are the
            # unified REST/MCP provenance.
            assert asset["prompt"] == "mcp native inspection"
            assert asset["parameters"]["prompt"] == "mcp native inspection"
            assert asset["seed"] == 4242
            assert asset["parameters"]["seed"] == 4242
            assert json.loads(
                server.upstream.generate_requests[0].content
            )["prompt"] == "mcp native inspection"
            inspection = _assert_success(
                client.call_tool("inspect_asset", {"asset_id": asset["id"]}),
                "inspect_asset",
            )
            assert_contract("Inspection", inspection)
            metadata = inspection["metadata"]
            assert metadata["digest_source"] == "local_sha256"
            assert metadata["upstream_sha256_verified"] is False
            assert metadata["sha256"] == hashlib.sha256(server.upstream.wav).hexdigest()
            assert metadata["bytes"] == len(server.upstream.wav)

            model = _assert_success(
                client.call_tool(
                    "get_model", {"model_id": "stable-audio", "version": "1"}
                ),
                "get_model",
            )
            duration = model["input_schema"]["properties"]["duration"]
            assert (duration["maximum"], duration["default"]) == (3.0, 3.0)

            # Native selects the unmodified API: no /models/load; one POST.
            assert server.upstream.load_requests == []
            assert "/models/load" not in server.upstream.paths
            assert len(server.upstream.generate_requests) == 1
            client.assert_no_fixture_exception()
            client.assert_protocol_only()


def test_mcp_native_whitespace_prompt_and_tampered_prompt_are_rejected(
    tmp_path: Path,
) -> None:
    """A16-D03: real stdio MCP sees pre-generate rejection and zero artifacts."""

    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with native_audio_http_server(tmp_path) as server:
        with mcp(server.base_url, token_path) as client:
            client.initialize()

            blank = _assert_success(
                client.call_tool(
                    "submit_job",
                    {
                        "project_id": "demo",
                        "model": {"id": "stable-audio", "version": "1"},
                        "parameters": {"prompt": " \t\n ", "duration": 1},
                        "idempotency_key": "a16-d03-mcp-blank-01",
                    },
                ),
                "submit_job",
            )
            failed_blank = _poll_job(client, blank["id"])
            assert failed_blank["state"] == "FAILED", failed_blank
            assert failed_blank["error"]["code"] == "INVALID_INPUT"
            assert failed_blank["artifact_ids"] == []
            assert server.upstream.generate_requests == []
            assert server.upstream.load_requests == []

            # The upstream changes the normalized prompt: reject and publish 0.
            server.upstream.artifact_prompt_override = "unexpected rewrite"
            submitted = _assert_success(
                client.call_tool(
                    "submit_job",
                    {
                        "project_id": "demo",
                        "model": {"id": "stable-audio", "version": "1"},
                        "parameters": {
                            "prompt": "  valid native prompt  ",
                            "duration": 1,
                        },
                        "idempotency_key": "a16-d03-mcp-tamper-01",
                    },
                ),
                "submit_job",
            )
            failed_tamper = _poll_job(client, submitted["id"])
            assert failed_tamper["state"] == "FAILED", failed_tamper
            assert failed_tamper["error"]["code"] == "ARTIFACT_INVALID"
            assert failed_tamper["artifact_ids"] == []
            assert len(server.upstream.generate_requests) == 1
            assert server.container.objects.reserved_bytes == 0
            assert server.container.objects.usage() == 0
            assets = httpx.get(
                f"{server.base_url}/v1/assets",
                params={"project_id": "demo"},
                headers=OPERATOR,
                timeout=30,
            )
            assert assets.status_code == 200, assets.text
            assert assets.json()["items"] == []
            client.assert_no_fixture_exception()
            client.assert_protocol_only()
