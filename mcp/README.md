# Creation Studio MCP server

A stdio [Model Context Protocol](https://modelcontextprotocol.io/) server for
Creation Studio.  It is a thin REST client: every tool maps to one
`../contracts/openapi.yaml` operation, successful API documents are returned in
`structuredContent`, and failures preserve the API `Error` object.

The server does **not** execute shells, write local files, import URLs, or
provide a remote HTTP MCP transport.  stdio is the only transport; stdout is
reserved for protocol messages and all diagnostics go to stderr.

## Requirements

- Python 3.12 (selected with uv)
- A running Creation Studio API
- A client-only token file with mode `0600`

## Install and run

```sh
cd mcp
uv sync --locked
uv run creation-mcp
```

`uv run creation-mcp` starts the stdio server and waits for the MCP
`initialize` handshake.  It writes nothing to stdout before the handshake.

## Configuration

Only two environment variables are read:

| Variable | Meaning |
|---|---|
| `CREATION_API_BASE` | API base URL. `https://…` anywhere, or `http://…` only for `127.0.0.1`, `::1` or `localhost`. A path prefix is allowed. Credentials, queries and fragments are rejected. |
| `CREATION_TOKEN_FILE` | Path to a file containing the bearer token. The token itself is never read from the environment, logged, or included in tool results. |

The token file must be a regular file owned by the current user and, on POSIX,
have no group or world permission bits; a `0644`/`0640` file, a file owned by
another user, a directory, or a missing file stops the server with exit code 2
and a message that contains neither the token nor the path. Create it with
`install -m 600`:

```sh
install -m 600 /dev/null ~/.config/creation-studio/token
printf '%s' "$CREATION_TOKEN" > ~/.config/creation-studio/token
```

HTTP client behaviour:

- connect timeout 2 s, read timeout 30 s, 45 s overall bound per tool call;
- redirects are never followed;
- proxy environment variables are ignored (`trust_env=False`);
- the bearer header is sent only to the configured API base.

## Tools

Tool names and `operationId` bindings come from
`../contracts/interfaces/mcp-tools.json`.

| Tool | Arguments | API operation |
|---|---|---|
| `list_projects` | `limit?`, `cursor?` | `listProjects` |
| `list_models` | `modality?`, `limit?`, `cursor?` | `listModels` |
| `get_model` | `model_id`, `version` | `getModel` |
| `get_gpu_status` | — | `getGpuStatus` |
| `submit_job` | `project_id`, one of `model: {id, version}` or `model_id` + `model_version`, `parameters`, `input_asset_ids?`, `priority?`, `idempotency_key` | `submitJob` |
| `get_job` | `job_id` | `getJob` |
| `list_jobs` | `project_id`, `state?`, `limit?`, `cursor?` | `listJobs` |
| `cancel_job` | `job_id` | `cancelJob` |
| `list_assets` | `project_id`, `modality?`, `tag?`, `limit?`, `cursor?` | `listAssets` |
| `get_asset` | `asset_id` | `getAsset` |
| `inspect_asset` | `asset_id`, `inline_image?` (default `false`) | `inspectAsset` |
| `export_asset` | `asset_id` | `exportAsset` |

### Job submission and polling

`submit_job` accepts exactly one model reference, published in the tool input
schema as `oneOf` and enforced at runtime with `INVALID_INPUT`:

- `model: {id, version}` (the OpenAPI `JobSubmit.model` shape), or
- the flat `model_id` + `model_version` pair.

Supplying both shapes, only one of the flat fields, or neither is rejected
locally before any HTTP request.  `submit_job` sends the `Idempotency-Key`
header and returns the `Job` as soon as the API accepts it (HTTP 202).  The
client owns polling: call `get_job` until the state is terminal.  Reusing the
same `idempotency_key` after an uncertain transport failure is safe and returns
the original job.

### Inspecting and exporting assets

- `inspect_asset` returns the API `Inspection` document with relative preview
  `content_url` values.  With `inline_image: true` the first preview whose
  declared MIME is PNG (or unspecified/generic) and whose size is at most
  512 KiB is confirmed from its bytes and attached as MCP `ImageContent`.
  `kind` is not used, so waveform, spectrogram and contact-sheet PNGs are
  eligible.  A preview explicitly declared as another type, a body without the
  PNG signature, and any preview over the cap are returned as URLs only.
  Preview URLs from the API are never dereferenced directly: the client
  rebuilds the path from the validated preview asset id, so a foreign absolute
  URL cannot redirect the request to another host.
- `export_asset` checks the asset metadata and performs an authenticated
  one-byte range request to confirm the caller can read the content.  It
  returns a **relative** download URL plus `media_type`, `bytes` and `sha256`.
  It never writes a file and accepts no destination path.

## Errors

Failures are MCP tool results with `isError: true`:

- A well-formed API `Error` is returned unchanged in `structuredContent`
  (`code`, `message`, `request_id`, optional `details`).  Codes such as
  `UNAUTHENTICATED` (401), `FORBIDDEN` (403), `NOT_FOUND` (404), `CONFLICT`
  (409), `INVALID_INPUT` (422), `RATE_LIMITED` (429) and `MODEL_UNAVAILABLE`
  (503) are preserved.
- Transport failures, timeouts and unexpected statuses become a sanitised
  `UPSTREAM_ERROR`.  Exception text, host names, file paths, prompts and tokens
  are never included.
- Local argument validation returns `INVALID_INPUT` with
  `request_id: "local"` and an `errors` array shaped like the API's 422 body.
- For `submit_job`, transport and timeout errors explicitly say that the same
  `idempotency_key` can be reused safely.

## Client configuration

Working examples are in [`clients/`](clients/):

- [`clients/opencode.json`](clients/opencode.json) — OpenCode local server
  entry (`mcp.creation-studio`, normalised to `mcp.servers` by OpenCode 2.5.1).
- [`clients/codex.toml`](clients/codex.toml) — Codex CLI
  `~/.codex/config.toml` entry.
- [`clients/claude-code.json`](clients/claude-code.json) — Claude Code
  `.mcp.json` entry.

All three pass only `CREATION_API_BASE` and `CREATION_TOKEN_FILE` and start
`creation-mcp`.  See [`clients/README.md`](clients/README.md) for the exact
versions exercised and the results.

## Tests

```sh
cd mcp
uv sync --locked
uv run pytest
```

The suite is offline after installation.  Unit tests use
`httpx.MockTransport` for every tool, error parity, sanitisation, the inline
image cap and idempotency propagation.  `tests/test_stdio.py` spawns the real
server over stdio, performs the MCP handshake, lists tools and calls tools
against a loopback HTTP fixture, and asserts that stdout contains only
JSON-RPC messages and that the token never appears in stdout or stderr.

## Limitations

- stdio only; no Streamable HTTP/remote MCP transport.
- no shell execution, arbitrary file access, uploads or URL import.
- no automatic polling or background jobs; the client controls polling.
- the inline preview cap is 512 KiB and only PNG previews are inlined.
