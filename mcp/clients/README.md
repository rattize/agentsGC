# MCP client examples

Each example starts `creation-mcp` over stdio and passes only
`CREATION_API_BASE` and `CREATION_TOKEN_FILE`.  Install the console script first
(`cd mcp && uv sync --locked`) or replace `creation-mcp` with
`uv --directory /path/to/creation-studio/mcp run creation-mcp`.

## OpenCode

[`opencode.json`](opencode.json) is a project or global OpenCode config:

```jsonc
{
  "mcp": {
    "creation-studio": {
      "type": "local",
      "command": ["creation-mcp"],
      "protocol": "legacy",
      "environment": {
        "CREATION_API_BASE": "http://127.0.0.1:8765",
        "CREATION_TOKEN_FILE": "/home/you/.config/creation-studio/token"
      }
    }
  }
}
```

`protocol: "legacy"` is intentional: the server implements the MCP `initialize`
handshake up to revision 2025-11-25.  OpenCode 2.5.1 accepts the entry above and
normalises it to `mcp.servers.creation-studio` internally; newer V2
documentation shows the `mcp.servers` wrapper directly.  Both forms configure
the same server.

## Codex CLI

[`codex.toml`](codex.toml) goes in `~/.codex/config.toml`:

```toml
[mcp_servers.creation-studio]
command = "creation-mcp"
args = []
env = { CREATION_API_BASE = "http://127.0.0.1:8765", CREATION_TOKEN_FILE = "/home/you/.config/creation-studio/token" }
```

Equivalent command:

```sh
codex mcp add creation-studio \
  --env CREATION_API_BASE=http://127.0.0.1:8765 \
  --env CREATION_TOKEN_FILE=/home/you/.config/creation-studio/token \
  -- creation-mcp
```

## Claude Code

[`claude-code.json`](claude-code.json) is a project `.mcp.json`:

```json
{
  "mcpServers": {
    "creation-studio": {
      "type": "stdio",
      "command": "creation-mcp",
      "args": [],
      "env": {
        "CREATION_API_BASE": "http://127.0.0.1:8765",
        "CREATION_TOKEN_FILE": "/home/you/.config/creation-studio/token"
      }
    }
  }
}
```

Equivalent command:

```sh
claude mcp add --scope project creation-studio \
  -e CREATION_API_BASE=http://127.0.0.1:8765 \
  -e CREATION_TOKEN_FILE=/home/you/.config/creation-studio/token \
  -- creation-mcp
```

## Verification results

Exercised against the real mock-profile API on `127.0.0.1:8767` with the
development fixture token in a `0600` file.  The API, client configs and token
were isolated in temporary directories; no user configuration was modified.

| Client | Version | Result | Evidence |
|---|---|---|---|
| OpenCode | 2.5.1 | **Connected** | `opencode mcp list --server …` → `✓ creation-studio  connected`; the OpenCode server reported `{"name":"creation-studio","status":{"status":"connected"}}` after the `initialize` handshake. |
| Codex CLI | 0.177.3 | **Connected and tool call verified** | `codex app-server` → `mcpServerStatus/list` returned `serverInfo` `creation-studio` 0.1.0 and all 12 tools with schemas; `mcpServer/tool/call` for `get_gpu_status` returned `GPU IDLE, 24000 of 24576 MiB free` and the `Gpu` structured document. |
| Claude Code | 2.1.345 | **Connected** | `claude mcp list` → `creation-studio: … ✔ Connected` (health check performs the stdio handshake and tool discovery). |

Tool invocation was not driven through OpenCode or Claude Code chat sessions
because that requires a model turn; their connection and handshake were
verified.  Codex exposed a model-free app-server path, so a full tool call was
verified there.  No client was left unconnected.

## Notes

- Keep the token file mode `0600`; only the path is passed to the server.  The
  server refuses a file with group/world permission bits or a file not owned by
  the current user, and never prints the token or its path.
- The server refuses `http://` bases outside loopback and never follows
  redirects.
- stdout is protocol-only; client-side logs belong on stderr.
- `export_asset` returns a relative URL.  A client that wants bytes must fetch
  it with the same bearer token; the MCP server never writes files.
