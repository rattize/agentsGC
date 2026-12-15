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
| `tests/integration/test_openapi_matrix.py` | A01/CS-19: every OpenAPI operation, documented status, required header (`Location`, `WWW-Authenticate`, `Retry-After`, `Content-Range`, `Accept-Ranges`), `nosniff`, error envelope and negative path. |
| `tests/integration/test_api_flow.py` | A01–A06, A09–A12, A17 over HTTP with the real mock control plane. |
| `tests/integration/test_failures.py` | Crash between artifact placement and DB commit, double-submit races, cancel/success races, disk-full/oversize, missing object, HTTP error matrix. |
| `tests/integration/test_process_lifecycle.py` | Real OS-process regressions: second Core on the same root, SIGKILL restart (INTERRUPTED/RESTARTED, QUEUED resume, SUCCEEDED preserved), durable LOADING over REST. |
| `tests/integration/test_audit_regressions.py` | Cross-cutting audit failures at the HTTP boundary: header-only PNG, corrupt object, tombstone reclamation, shipped Host/Origin, LOADING, changed snapshot. |
| `tests/integration/test_recheck_regressions.py` | R01–R10 of the independent recheck, driving the real app/runtime/adapter/ObjectStore/SQLite: managed cold start, binding preflight, execution admission and requeue, stop attribution quarantine, writer-contention deadline, capacity ledger, preview-only rejection, PNG scanlines, legacy snapshots and the session-scope matrix. |
| `tests/integration/RECHECK_REGRESSIONS.md` | Every `audit/recheck-58e1d50` finding mapped to a failing-on-`58e1d50` regression (plus the guards that already passed). |
| `tests/integration/AUDIT_REGRESSIONS.md` | Every `audit/TEST_RESULTS.md` failure mapped to a failing-on-`a6073a2` regression. |
| `tests/integration/ACCEPTANCE_MATRIX.md` | A01–A17 traceability with executed/skipped/delegated status. |
| `tests/integration/KNOWN_ISSUES.md` | Defects found but not fixed by this role, with owner/severity/reproduction. |
| `tests/e2e/test_mcp_stdio.py` | A14: real `creation-mcp` subprocess over stdio against a local mock API. Covers 12 tools, model schemas, error parity, waveform PNG and the exact/over 512 KiB inline cap. |
| `tests/e2e/test_browser_smoke.py` | A13: opt-in Playwright Chromium **and** Firefox at 1280×900 and 480×800, bound to the returned job/asset ids. |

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
uv run playwright install chromium firefox
(cd web && npm ci && npm run build)
CREATION_BROWSER_TESTS=1 uv run --no-sync pytest tests/e2e/test_browser_smoke.py -q
```

The test is marked `browser` and is skipped unless `CREATION_BROWSER_TESTS=1`.
Once enabled it **requires both engines**: a missing Playwright install, a
missing browser binary or a launch failure is a test failure, not a skip.  The
test starts the real mock application and serves `web/dist` from the same
origin (or uses `CREATION_WEB_BASE` when supplied).  It runs Chromium and
Firefox at 1280×900 and 480×800 as four separate cases, captures the job id
from the browser's own `POST /v1/jobs`, polls that id over REST, opens the
returned asset id and asserts PNG decode, WAV/OGG playback, GLB `model-viewer`
orbit, voxel canvas rendering, progress and cancellation.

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
- The standard Python CI job excludes `live_gpu`, `network` and `browser`
  markers.  The `release-e2e` job runs the real MCP stdio E2E; the opt-in
  `browser` workflow_dispatch job installs Playwright Chromium + Firefox and
  runs all four A13 cases.  A16 is never part of CI.
