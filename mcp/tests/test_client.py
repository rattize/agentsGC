from __future__ import annotations

import asyncio
import logging
import os

import httpx
import pytest

from creation_mcp import client as client_module
from creation_mcp.client import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    ClientConfig,
    ConfigError,
    CreationClient,
    load_config,
    read_token_file,
    validate_base_url,
)
from creation_mcp.errors import TIMEOUT_MESSAGE, TRANSPORT_MESSAGE
from creation_mcp.tools import ToolRunner

from conftest import BASE_URL, TOKEN, gpu_document, json_response


@pytest.mark.parametrize(
    "url",
    [
        "https://studio.example.test",
        "https://studio.example.test/",
        "https://studio.example.test/prefix",
        "http://127.0.0.1:8767",
        "http://localhost:8767",
        "http://[::1]:8767",
    ],
)
def test_base_url_accepts_https_and_loopback(url: str) -> None:
    assert validate_base_url(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "http://studio.example.test",
        "http://192.168.1.10:8767",
        "ftp://127.0.0.1:8767",
        "https://user:pass@studio.example.test",
        "https://studio.example.test?token=x",
        "https://studio.example.test#fragment",
        "http://127.0.0.1:8767/foo bar",
        "not-a-url",
        "",
    ],
)
def test_base_url_rejects_unsafe_values(url: str) -> None:
    with pytest.raises(ConfigError):
        validate_base_url(url)


def test_token_file_is_read_and_stripped(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text(f"  {TOKEN}\n", encoding="utf-8")
    path.chmod(0o600)
    assert read_token_file(path) == TOKEN


def test_token_file_rejects_control_characters(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text("header-value\ninjected", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ConfigError):
        read_token_file(path)


def test_token_file_rejects_a_group_or_world_readable_file(tmp_path) -> None:
    path = tmp_path / "leaky-token-file"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(ConfigError) as excinfo:
        read_token_file(path)
    message = str(excinfo.value)
    assert "group or others" in message
    # Neither the token nor the path may leak through the error.
    assert TOKEN not in message
    assert str(tmp_path) not in message
    assert "leaky-token-file" not in message


def test_token_file_rejects_group_readable_even_without_world_bits(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o640)
    with pytest.raises(ConfigError, match="group or others"):
        read_token_file(path)


def test_token_file_rejects_a_file_owned_by_another_user(tmp_path, monkeypatch) -> None:
    if os.name != "posix":
        pytest.skip("POSIX ownership is not available on this platform")
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o600)
    current_uid = os.geteuid()
    monkeypatch.setattr(client_module.os, "geteuid", lambda: current_uid + 1)
    with pytest.raises(ConfigError, match="owned by the current user"):
        read_token_file(path)


def test_token_file_rejects_a_directory(tmp_path) -> None:
    with pytest.raises(ConfigError, match="regular file"):
        read_token_file(tmp_path)


def test_missing_token_file_does_not_echo_the_path(tmp_path) -> None:
    path = tmp_path / "do-not-print-this-path"
    with pytest.raises(ConfigError) as excinfo:
        read_token_file(path)
    assert "could not be read" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)
    assert "do-not-print-this-path" not in str(excinfo.value)


def test_empty_token_file_is_rejected(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text("\n", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ConfigError):
        read_token_file(path)


def test_load_config_requires_both_variables(tmp_path) -> None:
    with pytest.raises(ConfigError, match="CREATION_API_BASE"):
        load_config({})
    with pytest.raises(ConfigError, match="CREATION_TOKEN_FILE"):
        load_config({"CREATION_API_BASE": BASE_URL})


def test_load_config_reads_only_the_token_file_path(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o600)
    config = load_config(
        {
            "CREATION_API_BASE": BASE_URL,
            "CREATION_TOKEN_FILE": str(path),
            # A plaintext token in the environment must be ignored.
            "CREATION_TOKEN": "environment-token-must-not-be-used",
        }
    )
    assert config.base_url == BASE_URL
    assert config.token == TOKEN
    assert TOKEN not in repr(config)


def test_load_config_rejects_an_insecure_token_file(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text(TOKEN, encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="group or others"):
        load_config(
            {"CREATION_API_BASE": BASE_URL, "CREATION_TOKEN_FILE": str(path)}
        )


def test_client_timeouts_and_redirect_policy() -> None:
    client = CreationClient(ClientConfig(base_url=BASE_URL, token=TOKEN))
    try:
        timeout = client._http.timeout
        assert timeout.connect == CONNECT_TIMEOUT_SECONDS == 2.0
        assert timeout.read == READ_TIMEOUT_SECONDS == 30.0
        assert client._http.follow_redirects is False
        assert client._http.trust_env is False
    finally:
        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_redirect_is_not_followed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/steal"})

    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await ToolRunner(client).call("get_gpu_status", {})
    finally:
        await client.aclose()
    assert len(seen) == 1
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"
    assert "elsewhere.example" not in result.content[0].text


@pytest.mark.asyncio
async def test_transport_failure_is_sanitised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-host-detail.invalid refused")

    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await ToolRunner(client).call("get_gpu_status", {})
    finally:
        await client.aclose()
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"
    assert result.structured_content["message"] == TRANSPORT_MESSAGE
    assert "secret-host-detail" not in result.content[0].text
    assert TOKEN not in result.content[0].text


@pytest.mark.asyncio
async def test_read_timeout_is_sanitised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream took too long")

    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await ToolRunner(client).call("get_gpu_status", {})
    finally:
        await client.aclose()
    assert result.structured_content["code"] == "UPSTREAM_ERROR"
    assert result.structured_content["message"] == TIMEOUT_MESSAGE
    assert "upstream took too long" not in result.content[0].text


@pytest.mark.asyncio
async def test_overall_tool_deadline_bounds_a_stalled_call(monkeypatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(2)
        return json_response(200, gpu_document())

    monkeypatch.setattr(client_module, "TOOL_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr("creation_mcp.tools.TOOL_DEADLINE_SECONDS", 0.05)

    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        started = asyncio.get_running_loop().time()
        result = await ToolRunner(client).call("get_gpu_status", {})
        elapsed = asyncio.get_running_loop().time() - started
    finally:
        await client.aclose()
    assert elapsed < 1.0
    assert result.is_error is True
    assert result.structured_content["code"] == "UPSTREAM_ERROR"


@pytest.mark.asyncio
async def test_internal_failure_logs_and_returns_no_secret(caplog) -> None:
    class SecretBearingFailure(Exception):
        pass

    def handler(request: httpx.Request) -> httpx.Response:
        raise SecretBearingFailure(f"upstream rejected Bearer {TOKEN}")

    caplog.set_level(logging.ERROR, logger="creation_mcp.tools")
    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await ToolRunner(client).call("get_gpu_status", {})
    finally:
        await client.aclose()

    assert result.is_error is True
    assert result.structured_content["code"] == "INTERNAL"
    assert TOKEN not in result.model_dump_json(by_alias=True)
    assert "SecretBearingFailure" in caplog.text
    assert TOKEN not in caplog.text
    assert "upstream rejected" not in caplog.text


@pytest.mark.asyncio
async def test_authorization_header_is_bearer_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response(200, gpu_document())

    client = CreationClient(
        ClientConfig(base_url=BASE_URL, token=TOKEN),
        transport=httpx.MockTransport(handler),
    )
    try:
        await ToolRunner(client).call("get_gpu_status", {})
    finally:
        await client.aclose()
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
