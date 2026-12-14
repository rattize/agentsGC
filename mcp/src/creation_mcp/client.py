"""REST client for the Creation API.

Configuration is read from two environment variables only:

``CREATION_API_BASE``
    ``https://`` origin, or ``http://`` with a loopback host.  Redirects are
    never followed.

``CREATION_TOKEN_FILE``
    Path to a client-only secrets file containing the bearer token.  The token
    itself is never read from the environment, logged, or echoed in errors.

The client never writes files: ``export_asset`` returns a relative download
URL and callers fetch it with their own tooling.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx

from creation_mcp.errors import (
    ToolError,
    api_error,
    unexpected_status,
    upstream_timeout,
    upstream_transport_error,
)

CONNECT_TIMEOUT_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 30.0
WRITE_TIMEOUT_SECONDS = 30.0
POOL_TIMEOUT_SECONDS = 2.0

# One tool call may perform at most two sequential requests (for example
# inspect_asset fetching an inspection and then a preview).  The overall bound
# keeps a stalled upstream from holding the MCP connection indefinitely.
TOOL_DEADLINE_SECONDS = 45.0

MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_TOKEN_FILE_BYTES = 4096
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
USER_AGENT = "creation-mcp/0.1.0"


class ConfigError(Exception):
    """Raised when the MCP server cannot build a safe REST client."""


@dataclass(frozen=True)
class ClientConfig:
    base_url: str
    token: str = field(repr=False)


def load_config(environ: Mapping[str, str] | None = None) -> ClientConfig:
    """Read and validate ``CREATION_API_BASE`` and ``CREATION_TOKEN_FILE``."""

    env = os.environ if environ is None else environ
    raw_base = env.get("CREATION_API_BASE")
    if not raw_base:
        raise ConfigError("CREATION_API_BASE is required")
    base_url = validate_base_url(raw_base)

    token_file = env.get("CREATION_TOKEN_FILE")
    if not token_file:
        raise ConfigError("CREATION_TOKEN_FILE is required")
    token = read_token_file(token_file)
    return ClientConfig(base_url=base_url, token=token)


def validate_base_url(raw: str) -> str:
    """Validate and normalise an API base URL.

    Only HTTPS, or HTTP on a loopback host, is accepted.  Credentials, queries
    and fragments are rejected; a path prefix is allowed and preserved.
    """

    candidate = raw.strip()
    if not candidate or any(
        character.isspace() or ord(character) < 0x20 for character in candidate
    ):
        raise ConfigError("CREATION_API_BASE is not a valid URL")
    try:
        parts = urlsplit(candidate)
    except ValueError:
        raise ConfigError("CREATION_API_BASE is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ConfigError("CREATION_API_BASE must use https or loopback http")
    if not parts.hostname:
        raise ConfigError("CREATION_API_BASE must include a host")
    if scheme == "http" and parts.hostname.lower() not in LOOPBACK_HOSTS:
        raise ConfigError("CREATION_API_BASE must use https unless the host is loopback")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("CREATION_API_BASE must not contain credentials")
    if parts.query or parts.fragment:
        raise ConfigError("CREATION_API_BASE must not contain a query or fragment")
    try:
        parts.port
    except ValueError:
        raise ConfigError("CREATION_API_BASE has an invalid port") from None
    return candidate.rstrip("/")


def read_token_file(path: str | os.PathLike[str]) -> str:
    """Read a bearer token from a client-only file without echoing its path.

    The file must be a regular file owned by the current user with no group or
    world permission bits (``0600``/``0400``).  Rejecting a permissive file
    before reading keeps a leaked token from being silently accepted; the
    failure message never contains the token or the path.
    """

    try:
        descriptor = os.open(os.fspath(path), os.O_RDONLY)
    except (OSError, ValueError):
        raise ConfigError("The token file could not be read") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError("The token file must be a regular file")
        # POSIX ownership and permission bits; Windows uses ACLs instead.
        if os.name == "posix":
            if info.st_uid != os.geteuid():
                raise ConfigError("The token file must be owned by the current user")
            if info.st_mode & 0o077:
                raise ConfigError(
                    "The token file must not be accessible by group or others"
                )
        raw = os.read(descriptor, MAX_TOKEN_FILE_BYTES + 1)
    except OSError:
        raise ConfigError("The token file could not be read") from None
    finally:
        os.close(descriptor)
    if len(raw) > MAX_TOKEN_FILE_BYTES:
        raise ConfigError("The token file is too large")
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeError:
        raise ConfigError("The token file could not be read") from None
    if not token:
        raise ConfigError("The token file is empty")
    if not token.isascii() or any(
        character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
        for character in token
    ):
        raise ConfigError("The token file contains invalid characters")
    return token


class CreationClient:
    """Small async client for the subset of the REST API exposed over MCP."""

    def __init__(
        self,
        config: ClientConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = config.base_url
        # ``trust_env=False`` keeps proxy environment variables from routing
        # loopback traffic, and ``follow_redirects=False`` is required by
        # docs/MCP_SPEC.md.
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(
                connect=CONNECT_TIMEOUT_SECONDS,
                read=READ_TIMEOUT_SECONDS,
                write=WRITE_TIMEOUT_SECONDS,
                pool=POOL_TIMEOUT_SECONDS,
            ),
            follow_redirects=False,
            trust_env=False,
            headers={
                "Authorization": f"Bearer {config.token}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_json(
        self,
        path: str,
        *,
        tool: str,
        params: Mapping[str, Any] | None = None,
        expected: tuple[int, ...] = (200,),
        uncertain: bool = False,
    ) -> dict[str, Any]:
        response = await self._send(
            "GET",
            path,
            tool=tool,
            params=_clean_params(params),
            expected=expected,
            uncertain=uncertain,
        )
        return _json_object(response)

    async def post_json(
        self,
        path: str,
        *,
        tool: str,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        expected: tuple[int, ...] = (200,),
        uncertain: bool = False,
    ) -> dict[str, Any]:
        response = await self._send(
            "POST",
            path,
            tool=tool,
            json=json,
            headers=headers,
            expected=expected,
            uncertain=uncertain,
        )
        return _json_object(response)

    async def get_bytes_limited(
        self,
        path: str,
        *,
        tool: str,
        max_bytes: int,
    ) -> tuple[bytes, str] | None:
        """Fetch a body, returning ``None`` as soon as it exceeds ``max_bytes``.

        The response is streamed so an oversized preview is never buffered in
        full.  The caller treats ``None`` as "too large to inline".
        """

        url = self._url(path)
        try:
            async with self._http.stream(
                "GET", url, headers={"Accept": "image/png"}
            ) as response:
                if response.status_code not in (200,):
                    await response.aread()
                    raise _response_error(response)
                content_type = response.headers.get("content-type", "")
                media_type = content_type.split(";", 1)[0].strip().lower()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        return None
                    chunks.append(chunk)
                return b"".join(chunks), media_type
        except ToolError:
            raise
        except httpx.TimeoutException:
            raise upstream_timeout() from None
        except httpx.TransportError:
            raise upstream_transport_error() from None

    async def verify_readable(self, path: str, *, tool: str) -> None:
        """Confirm that the authenticated caller can read an asset's content.

        A one-byte range request is used; if the server ignores ``Range`` the
        body is closed without being read.
        """

        url = self._url(path)
        try:
            async with self._http.stream(
                "GET", url, headers={"Range": "bytes=0-0", "Accept": "*/*"}
            ) as response:
                if response.status_code in (200, 206):
                    return
                await response.aread()
                raise _response_error(response)
        except ToolError:
            raise
        except httpx.TimeoutException:
            raise upstream_timeout() from None
        except httpx.TransportError:
            raise upstream_transport_error() from None

    async def _send(
        self,
        method: str,
        path: str,
        *,
        tool: str,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        expected: tuple[int, ...],
        uncertain: bool,
    ) -> httpx.Response:
        url = self._url(path)
        try:
            response = await self._http.request(
                method, url, params=params, json=json, headers=headers
            )
        except httpx.TimeoutException:
            raise upstream_timeout(uncertain=uncertain) from None
        except httpx.TransportError:
            raise upstream_transport_error(uncertain=uncertain) from None
        if response.status_code in expected:
            return response
        raise _response_error(response)

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            raise ValueError("API paths must be absolute")
        return f"{self._base_url}{path}"


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if params is None:
        return None
    cleaned = {key: value for key, value in params.items() if value is not None}
    return cleaned or None


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        raise unexpected_status(response.status_code) from None
    if not isinstance(payload, dict):
        raise unexpected_status(response.status_code)
    return payload


def _response_error(response: httpx.Response) -> ToolError:
    status = response.status_code
    if status < 400:
        # Redirects are never followed and unexpected success statuses are
        # treated as an upstream fault.
        return unexpected_status(status)
    body: Any = None
    if len(response.content) <= MAX_ERROR_BODY_BYTES:
        try:
            body = response.json()
        except ValueError:
            body = None
    return api_error(
        status,
        body,
        response.headers.get("x-request-id"),
        response.headers.get("retry-after"),
    )


__all__ = [
    "CONNECT_TIMEOUT_SECONDS",
    "READ_TIMEOUT_SECONDS",
    "TOOL_DEADLINE_SECONDS",
    "ClientConfig",
    "ConfigError",
    "CreationClient",
    "load_config",
    "read_token_file",
    "validate_base_url",
]
