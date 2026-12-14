from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import JOB_ID, TOKEN, gpu_document, job_document, page

SERVER_MODULE = "creation_mcp.server"
PROTOCOL_VERSION = "2025-11-25"


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


class _MockApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    records: list[RecordedRequest] = []

    def log_message(self, *args: Any) -> None:  # pragma: no cover - silence
        pass

    def _json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _record(self, body: bytes = b"") -> None:
        type(self).records.append(
            RecordedRequest(
                method=self.command,
                path=self.path,
                headers={key.lower(): value for key, value in self.headers.items()},
                body=body,
            )
        )

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._record()
        if self.path == "/v1/gpu":
            self._json(200, gpu_document())
        elif self.path == "/v1/projects":
            self._json(200, page([{"id": "demo", "name": "Demo Project"}]))
        else:
            self._json(
                404,
                {"code": "NOT_FOUND", "message": "The requested resource was not found", "request_id": "req-404"},
            )

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        self._record(body)
        if self.path == "/v1/jobs":
            self._json(202, job_document(), headers={"Location": f"/v1/jobs/{JOB_ID}"})
        else:
            self._json(
                404,
                {"code": "NOT_FOUND", "message": "The requested resource was not found", "request_id": "req-404"},
            )


@dataclass
class MockApi:
    base_url: str
    records: list[RecordedRequest]


@pytest.fixture
def mock_api():
    _MockApiHandler.records = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockApiHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield MockApi(base_url=f"http://{host}:{port}", records=_MockApiHandler.records)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def token_file(tmp_path) -> Path:
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o600)
    return path


def clean_env(**overrides: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("CREATION_")}
    env.update(overrides)
    return env


class StdioProcess:
    def __init__(self, *, env: dict[str, str], command: list[str] | None = None) -> None:
        self.proc = subprocess.Popen(
            command or [sys.executable, "-m", SERVER_MODULE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.stdout_lines: list[str] = []
        self.stderr_lines: list[str] = []
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.stdout_lines.append(line)
            self.lines.put(line)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line)

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def read(self, timeout: float = 10.0) -> dict[str, Any]:
        line = self.lines.get(timeout=timeout)
        return json.loads(line)

    def close(self, timeout: float = 15.0) -> tuple[int, list[str], str]:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        code = self.proc.wait(timeout=timeout)
        self._stdout_thread.join(timeout=2)
        self._stderr_thread.join(timeout=2)
        remaining: list[str] = []
        while True:
            try:
                remaining.append(self.lines.get_nowait())
            except queue.Empty:
                break
        return code, remaining, "".join(self.stderr_lines)

    def stop(self, timeout: float = 10.0) -> tuple[int, list[str], str]:
        self.proc.terminate()
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            self.proc.kill()
            code = self.proc.wait(timeout=timeout)
        self._stdout_thread.join(timeout=2)
        self._stderr_thread.join(timeout=2)
        remaining: list[str] = []
        while True:
            try:
                remaining.append(self.lines.get_nowait())
            except queue.Empty:
                break
        return code, remaining, "".join(self.stderr_lines)


def test_stdio_handshake_tools_list_and_tool_call(mock_api, token_file) -> None:
    env = clean_env(
        CREATION_API_BASE=mock_api.base_url,
        CREATION_TOKEN_FILE=str(token_file),
    )
    process = StdioProcess(env=env)
    try:
        process.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "0.0.1"},
                },
            }
        )
        initialized = process.read()
        assert initialized["jsonrpc"] == "2.0"
        assert initialized["id"] == 1
        assert initialized["result"]["serverInfo"]["name"] == "creation-studio"
        assert "tools" in initialized["result"]["capabilities"]

        process.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        process.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = process.read()
        names = [tool["name"] for tool in listed["result"]["tools"]]
        assert len(names) == 12
        assert set(names) == {
            "list_projects",
            "list_models",
            "get_model",
            "get_gpu_status",
            "submit_job",
            "get_job",
            "list_jobs",
            "cancel_job",
            "list_assets",
            "get_asset",
            "inspect_asset",
            "export_asset",
        }

        process.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_gpu_status", "arguments": {}},
            }
        )
        called = process.read()
        result = called["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["state"] == "IDLE"
        assert "GPU IDLE" in result["content"][0]["text"]

        process.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "submit_job",
                    "arguments": {
                        "project_id": "demo",
                        "model_id": "mock-image",
                        "model_version": "1",
                        "parameters": {"prompt": "a quiet test"},
                        "idempotency_key": "stdio-key-0001",
                    },
                },
            }
        )
        submitted = process.read()
        submitted_result = submitted["result"]
        assert submitted_result["isError"] is False
        assert submitted_result["structuredContent"]["id"] == JOB_ID

        # The documented model object alternative is accepted over stdio too.
        process.send(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "submit_job",
                    "arguments": {
                        "project_id": "demo",
                        "model": {"id": "mock-image", "version": "1"},
                        "parameters": {"prompt": "a quiet test"},
                        "idempotency_key": "stdio-key-0002",
                    },
                },
            }
        )
        submitted_object = process.read()
        assert submitted_object["result"]["isError"] is False
        assert submitted_object["result"]["structuredContent"]["id"] == JOB_ID

        # An ambiguous model reference is rejected locally, before HTTP.
        process.send(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "submit_job",
                    "arguments": {
                        "project_id": "demo",
                        "model": {"id": "mock-image", "version": "1"},
                        "model_id": "mock-image",
                        "model_version": "1",
                        "parameters": {"prompt": "a quiet test"},
                        "idempotency_key": "stdio-key-0003",
                    },
                },
            }
        )
        ambiguous = process.read()
        assert ambiguous["result"]["isError"] is True
        assert ambiguous["result"]["structuredContent"]["code"] == "INVALID_INPUT"

        # An error response is structured rather than a protocol failure.
        process.send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_job", "arguments": {"job_id": "not-a-uuid"}},
            }
        )
        rejected = process.read()
        assert rejected["result"]["isError"] is True
        assert rejected["result"]["structuredContent"]["code"] == "INVALID_INPUT"
    finally:
        code, remaining, stderr = process.close()

    assert code == 0
    assert remaining == []
    stdout_lines = process.stdout_lines
    # All stdout must be protocol messages: one JSON-RPC document per line.
    for line in stdout_lines:
        document = json.loads(line)
        assert document["jsonrpc"] == "2.0"
    stdout_text = "".join(stdout_lines)
    assert TOKEN not in stdout_text
    assert TOKEN not in stderr
    assert "Traceback" not in stderr

    assert [record.path for record in mock_api.records] == [
        "/v1/gpu",
        "/v1/jobs",
        "/v1/jobs",
    ]
    assert all(
        record.headers["authorization"] == f"Bearer {TOKEN}" for record in mock_api.records
    )
    assert mock_api.records[1].headers["idempotency-key"] == "stdio-key-0001"
    assert mock_api.records[2].headers["idempotency-key"] == "stdio-key-0002"
    assert json.loads(mock_api.records[1].body)["model"] == {"id": "mock-image", "version": "1"}
    assert json.loads(mock_api.records[2].body)["model"] == {"id": "mock-image", "version": "1"}


def test_server_writes_nothing_to_stdout_before_the_handshake(mock_api, token_file) -> None:
    env = clean_env(
        CREATION_API_BASE=mock_api.base_url,
        CREATION_TOKEN_FILE=str(token_file),
    )
    process = StdioProcess(env=env)
    try:
        with pytest.raises(queue.Empty):
            process.lines.get(timeout=1.0)
    finally:
        code, remaining, stderr = process.stop()
    assert code != 0  # terminated by the test
    assert remaining == []
    assert TOKEN not in stderr


def test_console_script_starts_and_waits_without_stdout(mock_api, token_file) -> None:
    script = Path(sys.executable).with_name("creation-mcp")
    if not script.exists():  # pragma: no cover - console script is installed by uv
        pytest.skip("creation-mcp console script is not installed")
    env = clean_env(
        CREATION_API_BASE=mock_api.base_url,
        CREATION_TOKEN_FILE=str(token_file),
    )
    process = StdioProcess(env=env, command=[str(script)])
    try:
        with pytest.raises(queue.Empty):
            process.lines.get(timeout=1.0)
    finally:
        code, remaining, stderr = process.stop()
    assert code != 0
    assert remaining == []
    assert TOKEN not in stderr


def test_missing_configuration_fails_without_stdout() -> None:
    process = StdioProcess(env=clean_env())
    try:
        code, remaining, stderr = process.close()
    finally:
        if process.proc.poll() is None:  # pragma: no cover - defensive
            process.proc.kill()
    assert code == 2
    assert remaining == []
    assert "CREATION_API_BASE is required" in stderr


def test_insecure_token_file_fails_without_stdout_or_secrets(tmp_path) -> None:
    insecure = tmp_path / "leaky-token-path"
    insecure.write_text(TOKEN, encoding="utf-8")
    insecure.chmod(0o644)
    process = StdioProcess(
        env=clean_env(
            CREATION_API_BASE="http://127.0.0.1:8767",
            CREATION_TOKEN_FILE=str(insecure),
        )
    )
    try:
        code, remaining, stderr = process.close()
    finally:
        if process.proc.poll() is None:  # pragma: no cover - defensive
            process.proc.kill()
    assert code == 2
    assert remaining == []
    assert "group or others" in stderr
    assert TOKEN not in stderr
    assert "leaky-token-path" not in stderr
    assert str(tmp_path) not in stderr


def test_unreadable_token_file_does_not_echo_its_path(tmp_path) -> None:
    missing = tmp_path / "private-token-path"
    process = StdioProcess(
        env=clean_env(
            CREATION_API_BASE="http://127.0.0.1:8767",
            CREATION_TOKEN_FILE=str(missing),
        )
    )
    try:
        code, remaining, stderr = process.close()
    finally:
        if process.proc.poll() is None:  # pragma: no cover - defensive
            process.proc.kill()
    assert code == 2
    assert remaining == []
    assert "token file could not be read" in stderr
    assert "private-token-path" not in stderr
    assert str(tmp_path) not in stderr
