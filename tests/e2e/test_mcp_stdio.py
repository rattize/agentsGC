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

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import tomllib
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from studio.app import create_app
from tests.integration.support import (
    AGENT,
    OPERATOR,
    base_config,
    write_config,
)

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
    app = create_app(
        data_dir=tmp_path / "data", config_path=config_path, profile="mock"
    )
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
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _write(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.process.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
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
        stderr = ""
        if self.process.stderr is not None:
            try:
                stderr = self.process.stderr.read()
            except Exception:  # pragma: no cover - diagnostics only
                stderr = ""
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
        result = self.request(
            "tools/call", {"name": name, "arguments": arguments}
        )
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
def test_mcp_stdio_round_trip(tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.skip("uv is not on PATH")
    token_path = _token_file(tmp_path, OPERATOR["Authorization"].split()[1])
    with api_server(tmp_path) as base_url:
        with mcp(base_url, token_path) as client:
            initialized = client.initialize()
            assert initialized.get("serverInfo")
            assert "capabilities" in initialized

            tools = {tool["name"] for tool in client.tools()}
            assert set(CONTRACT_TOOLS) <= tools, sorted(set(CONTRACT_TOOLS) - tools)

            models = client.structured(client.call_tool("list_models", {}))
            assert models

            submitted = client.call_tool(
                "submit_job",
                {
                    "project_id": "demo",
                    "model": {"id": "mock-image", "version": "1"},
                    "parameters": {"prompt": "mcp round trip", "seed": 7},
                    "idempotency_key": "mcp-roundtrip-0001",
                },
            )
            job = client.structured(submitted)
            assert isinstance(job, dict) and job.get("id"), submitted
            job_id = job["id"]

            deadline = time.monotonic() + 30
            state = job.get("state")
            while state not in ("SUCCEEDED", "FAILED", "CANCELLED") and time.monotonic() < deadline:
                time.sleep(0.05)
                job = client.structured(client.call_tool("get_job", {"job_id": job_id}))
                state = job.get("state")
            assert state == "SUCCEEDED", job
            assert job["artifact_ids"]
            asset_id = job["artifact_ids"][0]

            inspection = client.structured(
                client.call_tool(
                    "inspect_asset", {"asset_id": asset_id, "inline_image": True}
                )
            )
            assert inspection.get("asset_id") == asset_id
            assert inspection.get("previews")

            exported = client.structured(
                client.call_tool("export_asset", {"asset_id": asset_id})
            )
            url_key = next(
                (key for key in exported if "url" in key.lower()), None
            )
            assert url_key is not None, exported
            assert str(exported[url_key]).startswith("/v1/assets/")
            assert exported.get("media_type")
            assert exported.get("bytes", 0) > 0
            assert exported.get("sha256")

            cancel_target = client.structured(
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
                )
            )
            cancelled = client.structured(
                client.call_tool("cancel_job", {"job_id": cancel_target["id"]})
            )
            assert cancelled.get("state") in ("CANCELLING", "CANCELLED")
            deadline = time.monotonic() + 30
            while cancelled.get("state") != "CANCELLED" and time.monotonic() < deadline:
                time.sleep(0.05)
                cancelled = client.structured(
                    client.call_tool("get_job", {"job_id": cancel_target["id"]})
                )
            assert cancelled.get("state") == "CANCELLED"
            assert cancelled.get("artifact_ids") == []

            client.assert_protocol_only()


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
