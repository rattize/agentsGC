# Wave 2 — MCP implementation brief

You are the MCP implementation agent for Creation Studio.  Work **only** inside
the git worktree assigned to you.  Never read from or write to another
worktree, and never modify `contracts/`, `docs/`, `prompts/`, `studio/`, `web/`,
`tests/` or root dependency files.

Read first: `AGENTS.md`, `prompts/agent-mcp.md`, `docs/MVP_SCOPE.md`,
`docs/ARCHITECTURE.md`, `docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`,
`docs/MCP_SPEC.md`, `docs/API_SPEC.md`, `docs/SECURITY.md`,
`docs/ACCEPTANCE_TESTS.md`, `contracts/openapi.yaml`,
`contracts/interfaces/mcp-tools.json`, `contracts/schemas/types.json`,
`docs/PROGRESS.md`, `docs/DECISIONS.md`.

## Ownership

Editable: `mcp/` only (its own `pyproject.toml`, `uv.lock`, source, tests,
client config examples, README).

Forbidden: everything outside `mcp/`.  Read-only access to `contracts/` is
allowed.

## Environment

Python 3.12 via uv.  `mcp/` is an independent uv project with its own lock.
Network is available for the initial dependency install.  Use the official
Python MCP SDK (`mcp`) pinned in `mcp/uv.lock`; `httpx` for the REST client.

## Deliverables

### 1. Package

- `mcp/pyproject.toml` with `requires-python = ">=3.12,<3.13"`, dependency
  `mcp` (pin the resolved version in `uv.lock`), `httpx`, and a console script
  `creation-mcp = "creation_mcp.server:main"`.
- `mcp/src/creation_mcp/`:
  - `server.py`: stdio MCP server (`mcp.server.stdio`), stdout reserved for the
    protocol, logs to stderr only.
  - `client.py`: REST client.  Base URL from `CREATION_API_BASE` (HTTPS or
    loopback HTTP, no redirects), token read from the file path in
    `CREATION_TOKEN_FILE` (never from the environment value itself, never
    logged).  Timeouts: connect 2 s, read 30 s; overall per-tool bound.
  - `tools.py`: tool definitions and argument/output shaping.
  - `errors.py`: API `Error` → MCP `isError` with structured data; transport
    failure → sanitized `UPSTREAM_ERROR`; no paths, tokens, prompts or raw
    upstream text in messages.
- Tool names and bindings come from `contracts/interfaces/mcp-tools.json`:
  `list_projects`, `list_models`, `get_model`, `get_gpu_status`,
  `submit_job`, `get_job`, `list_jobs`, `cancel_job`, `list_assets`,
  `get_asset`, `inspect_asset`, `export_asset`.
- Argument shapes mirror the OpenAPI path/query/body:
  - `submit_job` takes `project_id`, `model_id`, `model_version`, `parameters`,
    optional `input_asset_ids`, optional `priority`, and a required
    `idempotency_key`.  It returns the Job immediately (HTTP 202) with its id;
    the client controls polling.
  - `get_model(model_id, version)`; `list_models(modality?)`.
  - `export_asset(asset_id)` returns a relative download URL plus
    `media_type`, `bytes`, `sha256`.  It never writes local files and never
    accepts a destination path.
  - `inspect_asset(asset_id, inline_image=false)`: when `inline_image` is true,
    attach at most the first PNG preview asset (max 512 KiB) as MCP
    `ImageContent`; otherwise return metadata and relative preview URLs.
- Successful responses put the API JSON in `structuredContent` and a short
  human summary in `content`.
- `submit_job` on an uncertain transport failure must tell the caller the same
  idempotency key can be reused safely.
- No shell execution, arbitrary file access, URL import, or credential
  echoing.

### 2. Client configuration examples

`mcp/clients/` with working examples for:
- OpenCode (`opencode.json` style MCP server entry),
- Codex,
- Claude Code.
Each uses `command: creation-mcp` (or the uv invocation) and only passes
`CREATION_API_BASE` and `CREATION_TOKEN_FILE`.  Document which clients were
actually exercised and which were not.

### 3. Tests (`mcp/tests/`)

- Unit tests with `httpx.MockTransport`: every tool's request path/query/body,
  structured success, 401/403/404/409/422/429/503 error parity, transport
  failure sanitization, `export_asset` relative URL, `inspect_asset` inline
  image size cap (512 KiB) and non-PNG rejection, idempotency key propagation.
- `test_stdio.py`: spawn the server as a subprocess over stdio, run the MCP
  initialize handshake, `tools/list`, one tool call against a local mock HTTP
  server (start a tiny ASGI app with uvicorn in a fixture, or use an in-process
  HTTP server), assert stdout contains only protocol messages.
- Assert the token string never appears in captured stderr/stdout.

### 4. Commands

- `cd mcp && uv sync --locked && uv run pytest` must pass offline after the
  initial install.
- `uv run creation-mcp` must start and wait on stdio without writing to
  stdout before the handshake.

## Commit and report

Commit on your branch: `feat(mcp): stdio MCP server over the Creation REST API`.

Report: base/HEAD SHA, changed paths, `uv sync`/`uv run pytest` results, tool
list, which clients were actually connected (with versions) and which were not,
and any error-parity gaps.
