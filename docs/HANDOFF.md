# Hand-off record

Per-branch delivery record required by `docs/TASKS.md`: base SHA, HEAD SHA,
changed scope, commands and results, and remaining items.  All branches were
created from the wave base recorded below and merged into `main` by the lead.

## Wave 0 — foundation

| Item | Value |
|---|---|
| Branch | `main` |
| Base | `08ef632` |
| HEAD | `8e4ee8e` |
| Scope | root packaging, `studio/{contracts,core,api}`, `migrations/0001`, `config/`, `tests/core/`, `docs/{PROGRESS,DECISIONS}.md` |
| Commands | `uv sync --locked --extra test`; `uv run pytest tests/core` → 44 passed |
| Remaining | Runtime/Backends factories were stubs by design |

## Wave 1 — Core

| Item | Value |
|---|---|
| Branch | `impl/core` |
| Base | `1957abd` |
| HEAD | `e2feb2b` |
| Scope | `studio/api/{jobs,assets}.py`, `studio/core/{jobs,assets,dispatch,media}.py`, `studio/storage/`, `studio/app.py`, `studio/core/container.py`, `tests/core/` |
| Commands | `uv run pytest tests/core` → 112 passed |
| Remaining | Real adapters/runtime were other branches; tests used `tests/core/fakes.py` |

## Wave 1 — Runtime

| Item | Value |
|---|---|
| Branch | `impl/runtime` |
| Base | `1957abd` |
| HEAD | `cc7033f` |
| Scope | `studio/runtime/`, `ops/runtime/`, `tests/runtime/` |
| Commands | `uv run pytest tests/runtime` → 117 passed; `tests/core` → 44 passed |
| Remaining | A16 real NVML/systemd/cgroup verification not executed |

## Wave 1 — Backends

| Item | Value |
|---|---|
| Branch | `impl/backends` |
| Base | `1957abd` |
| HEAD | `796c2d9` |
| Scope | `studio/backends/`, `ops/stable-audio/`, `tests/backends/` |
| Commands | `uv run pytest tests/backends` → 92 passed; `tests/core` → 44 passed |
| Remaining | Real Stable Audio instance is an operator-provisioned gate |

## Wave 2 — Frontend

| Item | Value |
|---|---|
| Branch | `impl/frontend` |
| Base | `188bd84` |
| HEAD | `7a79acd` |
| Scope | `web/` only |
| Commands | `npm ci`; `npm run build`; `npm test` → 34 passed; A13 browser smoke → 1 passed (Chromium 160 + Firefox 162, 1280×900 and 480×800) |
| Remaining | Real WebGL GLB/voxel rendering is only exercised through the viewer fallback; visual layout review is not a substitute for a design review |

## Wave 2 — MCP

| Item | Value |
|---|---|
| Branch | `impl/mcp` |
| Base | `188bd84` |
| HEAD | `05240b0` |
| Scope | `mcp/` only |
| Commands | `uv sync --locked`; `uv run pytest` → 101 passed |
| Remaining | Client tool invocation was driven only for Codex; OpenCode/Claude Code were connected but not driven by a model turn |

## Wave 2 — Integration QA

| Item | Value |
|---|---|
| Branch | `impl/tests` |
| Base | `188bd84`, then merged `main` at `c45a838` |
| HEAD | `c641ba0` |
| Scope | `tests/integration/`, `tests/e2e/`, `.github/workflows/ci.yml` |
| Commands | `uv run pytest tests/integration` → 45 passed, 2 xfailed (defects); full suite 368 passed, 3 skipped |
| Remaining | A13 browser opt-in, A16 hardware, CI not run on GitHub |

## Integration merges on `main`

| Merge | Branch |
|---|---|
| `e6c669c` | `impl/core` |
| `580ba3c` | `impl/runtime` |
| `f458acf` | `impl/backends` |
| `31e2805` | `impl/mcp` |
| `5093836` | `impl/tests` |
| `e465a57` | `impl/frontend` |

Post-merge fixes on `main` are recorded in `docs/PROGRESS.md` and
`docs/DECISIONS.md` (startup order, session credential binding, config example,
same-origin static serving, disabled mock backend, idempotent replay, MCP
`submit_job` model shape, upstream `interrupted` mapping).

## Final verification (main)

```sh
uv sync --locked --extra test
uv run pytest                         # 374 passed, 1 skipped (A13 opt-in)
(cd web && npm ci && npm run build && npm test)   # build ok, 34 passed
(cd mcp && uv sync --locked && uv run pytest)     # 101 passed
```

A13 browser smoke (opt-in): `CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:5173`
  `uv run pytest tests/e2e/test_browser_smoke.py -q` → 1 passed (Chromium 160,
  Firefox 162; 1280×900 and 480×800).  Playwright is installed only in the
  local environment, not in `uv.lock`.

Not executed: A16 real hardware, real Stable Audio generation, GitHub CI.
