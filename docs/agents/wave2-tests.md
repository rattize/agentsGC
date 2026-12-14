# Wave 2 — Integration QA brief

You are the Integration QA agent for Creation Studio.  Work **only** inside the
git worktree assigned to you.  Never read from or write to another worktree, and
never modify application code, contracts, dependency files or deployment
configuration.

Read first: `AGENTS.md`, `prompts/agent-tests.md`, `docs/MVP_SCOPE.md`,
`docs/ARCHITECTURE.md`, `docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`,
`docs/ACCEPTANCE_TESTS.md`, `docs/JOB_LIFECYCLE.md`, `docs/GPU_LIFECYCLE.md`,
`docs/SECURITY.md`, `docs/ASSET_SPEC.md`, `docs/API_SPEC.md`,
`docs/MCP_SPEC.md`, `docs/AUDIT_CHECKLIST.md`, all of `contracts/`,
`docs/PROGRESS.md`, `docs/DECISIONS.md`.

## Ownership

Editable: `tests/integration/`, `tests/e2e/`, `.github/workflows/`.

Forbidden: `studio/`, `web/`, `mcp/`, `contracts/`, `docs/`, `prompts/`,
`migrations/`, `config/`, root `pyproject.toml`/`uv.lock`, and the other roles'
test directories (`tests/core/`, `tests/runtime/`, `tests/backends/`).

If you find an application defect, do not fix it: record the exact
reproduction, expected vs actual, severity and the owning role in your final
report and in `tests/integration/KNOWN_ISSUES.md` (allowed, under your
ownership).

## Deliverables

### 1. Acceptance traceability

`tests/integration/ACCEPTANCE_MATRIX.md` mapping A01–A17 to concrete test
files/functions or to an explicit skip reason (A16 real hardware must be
skipped with the operator conditions listed).

### 2. Contract tests (`tests/integration/test_contracts.py`)

- Run the repository contract validator
  (`contracts/validate.py`) in-process or as a subprocess.
- Validate every fixture and every live API response kind against
  `contracts/schemas/types.json`.
- Assert `contracts/interfaces/mcp-tools.json` operations exist in
  `contracts/openapi.yaml`.
- Assert the app's public OpenAPI surface matches the contract paths/methods
  (the app intentionally disables `/openapi.json`; compare route tables to
  `contracts/openapi.yaml` instead).

### 3. HTTP mock E2E (`tests/integration/test_api_flow.py`)

Drive the real application (`studio.app.create_app` with `CREATION_PROFILE=mock`
and a temporary data dir) with `fastapi.testclient.TestClient`:

- A01/A02: auth matrix (401/403/404), operator/agent sharing, session cookie,
  Origin rejection, token rotation invalidating sessions.
- A03: idempotent submit, conflict, schema 422, actor spoofing, 202+Location.
- A04/A05: real dispatcher with the real mock backends and the real Runtime in
  fake mode — submit several jobs, observe GPU exclusivity, CPU parallelism,
  interactive fairness, cancel at multiple states, no artifacts after cancel.
- A06: restart recovery by closing and recreating the app on the same data dir
  while a job is mid-flight (use the fake runtime's controllable clock/steps
  or a stalling mock job).
- A09/A10/A11: import/generate round trip, tombstone, used-input 409, Range
  206/416, PNG/WAV/GLB/voxel bytes parsed by independent parsers, same
  seed/prompt → same SHA, preview/provenance links.
- A12: cursor tampering, 429 with Retry-After, inactive backend 503, tag
  replacement.
- A17: no CUDA/model/network; assert `studio.app` import does not load torch.

If the real runtime's fake mode needs a deterministic clock, use its public
test seam rather than reaching into private attributes.  If no seam exists,
record it as an integration blocker instead of monkeypatching internals.

### 4. Failure and race tests (`tests/integration/test_failures.py`)

- Kill the app between artifact placement and DB commit (simulate with the
  documented fault-injection hooks or by seeding objects + restarting) and
  assert no partial publication and orphan recovery.
- Double-submit race with threads: exactly one job row, both callers get the
  same id.
- Concurrent cancel + success: exactly one terminal state, artifacts either
  fully published or absent.
- Disk-full and oversized upload rejections do not mutate other assets.
- MCP/HTTP error parity for 401/403/404/409/422/429/503.

### 5. MCP and browser smoke (`tests/e2e/`)

- `test_mcp_stdio.py`: spawn `mcp`'s `creation-mcp` subprocess against a
  locally started fake/mock API, run initialize + tools/list + submit + poll +
  cancel + inspect/export, assert protocol-only stdout.
- Browser tests with Playwright are **opt-in** (`@pytest.mark.browser`),
  excluded from the standard command; document the install step.  Cover
  login, generate, job completion/cancel, asset preview, GLB/voxel viewers at
  1280 px and a narrow viewport when the browser is available.
- If Playwright cannot be installed offline, record it as skipped with the
  exact command an operator must run.

### 6. CI (`.github/workflows/ci.yml`)

- Jobs: `python` (`uv sync --locked --extra test`, `uv run pytest tests/core
  tests/runtime tests/backends tests/integration`), `web` (`npm ci`, build,
  test), `mcp` (`uv sync --locked`, pytest).
- No CUDA, no model weights, no external services, no network at test time.
- A16 is never run in CI.

### 7. Standard command

Add `tests/integration/README.md` documenting:

```sh
uv sync --locked --extra test
uv run pytest tests/core tests/runtime tests/backends tests/integration
```

and the opt-in hardware/browser commands.

## Quality bar

- All standard tests must pass against the integrated worktree.  Do not weaken
  assertions or skip a standard test to make it pass; report the defect.
- Tests must be independent (fresh temporary data dir per test), deterministic
  and offline.
- No test-only authorization bypass, no direct DB pokes that bypass the API
  unless the scenario explicitly targets restart/recovery.

## Commit and report

Commit on your branch: `test(integration): acceptance matrix, E2E, failure and CI coverage`.

Report: base/HEAD SHA, changed paths, exact commands and results, the A01–A17
matrix with executed/skipped status, defects found (file, line, reproduction,
severity, owner), and anything not verifiable in this environment.
