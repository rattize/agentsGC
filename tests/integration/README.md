# Integration and end-to-end tests

Owned by the Integration QA role (`tests/integration/`, `tests/e2e/`,
`.github/workflows/`).  The suites drive the **real** application
(`studio.app.create_app`) with `CREATION_PROFILE=mock`, the real dispatcher,
real SQLite storage, the real mock adapters and the real Runtime in fake mode.
They are offline, deterministic and use a fresh temporary data directory per
test.

## Standard command

```sh
uv sync --locked --extra test
uv run pytest tests/core tests/runtime tests/backends tests/integration
```

The full repository suite is:

```sh
uv run pytest -q
```

`tests/e2e` is collected by the full command but its MCP test skips when
`mcp/pyproject.toml` is absent and its browser test is opt-in.  The CI Python
job runs only the standard four directories.

## What runs where

| Path | Purpose |
|---|---|
| `tests/integration/test_contracts.py` | A01: contract validator, examples, fixtures, MCP operation mapping, OpenAPI route table, all JSON response kinds. |
| `tests/integration/test_api_flow.py` | A01–A06, A09–A12, A17 over HTTP with the real mock control plane. |
| `tests/integration/test_failures.py` | Crash between artifact placement and DB commit, double-submit races, cancel/success races, disk-full/oversize, missing object, HTTP error matrix. |
| `tests/integration/ACCEPTANCE_MATRIX.md` | A01–A17 traceability with executed/skipped/delegated status. |
| `tests/integration/KNOWN_ISSUES.md` | Defects found but not fixed by this role, with owner/severity/reproduction. |
| `tests/e2e/test_mcp_stdio.py` | A14: real `creation-mcp` subprocess over stdio against a local mock API. Skips when `mcp/` is absent. |
| `tests/e2e/test_browser_smoke.py` | A13: opt-in Playwright smoke. |

## Opt-in MCP smoke

After the MCP branch is merged:

```sh
uv sync --locked --extra test
(cd mcp && uv sync --locked)
uv run pytest tests/e2e/test_mcp_stdio.py -q
```

The test starts a local mock API with uvicorn on an ephemeral loopback port,
writes a `0600` token file and launches the MCP server with
`CREATION_API_BASE` plus a token-file environment variable
(`CREATION_TOKEN_FILE`, with `CREATION_TOKEN_PATH` and
`CREATION_API_TOKEN_FILE` also set).  It asserts that stdout contains only
JSON-RPC protocol lines.

## Opt-in browser smoke

```sh
uv pip install playwright
uv run playwright install chromium
(cd web && npm ci && npm run build)
# Serve web/dist (or the frontend preview server) with /v1 proxied to the mock API:
CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:4173 \
  uv run pytest tests/e2e/test_browser_smoke.py -q
```

The test is marked `browser`, requires the explicit environment variable and
skips when `web/`, Playwright or the browser binary is absent.  It covers login,
generate, job completion/cancel, asset preview and the GLB/voxel viewers at
1280×900 and 480×800.

## A16 — real hardware (never in CI)

A16 is an operator-run acceptance and is not executed or claimed here.  It
requires a dedicated operator-approved systemd unit and existing model cache
(no new weights), recorded temperature/free MiB/cgroup at each step, a short
WAV with warm reuse/cancel/failure-stop, idle expiry with an inactive unit and
empty cgroup and no managed CUDA context in NVML, a `reuse_key` switch across
two managed profiles sharing the cache, waiting for an external LLM without
stopping it, a GET health check of the existing single service, and measured
GPU-profile limits with a safety margin.  See `tests/integration/ACCEPTANCE_MATRIX.md`.

## Constraints

- No CUDA, model weights, external services or outbound network in the standard
  tests.  Dependency installation happens before the test command.
- No test-only authorization bypass.  Direct SQLite inserts are used only for
  restart/recovery scenarios where the fault is the point of the test.
- Application defects are recorded in `KNOWN_ISSUES.md`, not fixed here.
- The Python CI job excludes `live_gpu`, `network` and `browser` markers and
  does not collect `tests/e2e`.
