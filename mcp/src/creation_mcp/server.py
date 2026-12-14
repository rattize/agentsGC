"""stdio MCP server for Creation Studio.

stdout carries MCP protocol messages only.  Diagnostics go to stderr.  The
server is a thin REST client: it never executes shells, writes files or imports
URLs.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

import mcp_types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from creation_mcp import __version__
from creation_mcp.client import ClientConfig, ConfigError, CreationClient, load_config
from creation_mcp.tools import TOOLS, ToolRunner

logger = logging.getLogger("creation_mcp")

INSTRUCTIONS = (
    "Creation Studio exposes its REST API through these tools. submit_job is "
    "asynchronous: it returns a Job immediately (HTTP 202) and the client polls "
    "get_job. Reuse the same idempotency_key when retrying an uncertain submit. "
    "export_asset returns a relative download URL; this server never writes "
    "local files."
)


def build_server(
    client: CreationClient,
    *,
    version: str = __version__,
) -> Server[Any]:
    """Build the low-level MCP server with the fixed tool manifest."""

    runner = ToolRunner(client)

    async def on_list_tools(
        _context: Any, _params: Any
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(TOOLS))

    async def on_call_tool(
        _context: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        return await runner.call(params.name, params.arguments)

    return Server(
        "creation-studio",
        version=version,
        title="Creation Studio",
        instructions=INSTRUCTIONS,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def configure_logging(level: str | None = None) -> None:
    """Send every log record to stderr; stdout is reserved for the protocol."""

    logging.basicConfig(
        level=(level or "INFO").upper(),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


async def _serve(config: ClientConfig | None = None) -> None:
    resolved = config if config is not None else load_config()
    client = CreationClient(resolved)
    try:
        server = build_server(client)
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        await client.aclose()


def main() -> None:
    configure_logging()
    try:
        asyncio.run(_serve())
    except ConfigError as exc:
        # ConfigError messages never contain the token or its file path.
        logger.error("%s", exc)
        raise SystemExit(2) from None
    except KeyboardInterrupt:  # pragma: no cover - interactive shutdown
        pass


if __name__ == "__main__":
    main()
