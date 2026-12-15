# Audit remediation progress

Source: `audit/{AUDIT_REPORT,FINDINGS,REQUIREMENTS_MATRIX,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`.
Audited implementation: `a6073a2`. Baseline specification: `4656e7c` (+ idle clarification `08ef632`).
Starting HEAD for remediation: `ad61598` (includes the audit as a historical record).

This file tracks work packages W1–W6, their branches, commits, findings, and the
regression that proves each correction. The audit documents themselves are not
edited.

## Status board

| Package | Findings | Branch | State |
|---|---|---|---|
| W1 Core ownership / queue / deadlines / packaging | CS-01, CS-05, CS-09, CS-10, CS-18, CS-20 (Core) | `fix/w1-core` | merged (`5a6f553`) |
| W2 Runtime ownership / unit binding / fail-closed | CS-02, CS-03, CS-04, CS-11, CS-17 | `fix/w2-runtime` | merged (`d651650`) |
| W4 Backends Stable Audio qualification | CS-13, CS-21 (adapter docs) | `fix/w4-backends` | merged (`908bdcc`) |
| W3 Assets, body limits, storage, provenance, GC | CS-06, CS-07, CS-08, CS-12, CS-16 | `fix/w3-storage` | merged (`c1ee4eb`) |
| W5 Bundled UX + stdio MCP | CS-14 (web), CS-15, CS-20 (MCP) | `fix/w5-clients` | merged (`cb28b31`) |
| W6 Integration QA / release gate | CS-19, all cross-cutting | `fix/w6-qa` | merged (`0043b62`) |
| Maintainer wiring | CS-04/CS-13 health + binding, CS-14 Core, CS-21 decisions | `main` | merged (`8da60ae`, `0193875`, `b0da94c`) |

## Work package results

Each package added a regression that reproduces the audit observation before
the fix; all standard runs are offline, model-free and do not use CUDA.

- **W1 (CS-01, CS-05, CS-09, CS-10, CS-18, CS-20)** — `studio.lock` flock is
  acquired before migrations/DB/recovery and released on failed startup or
  shutdown; one claim deadline runs through preparation, admission, execution,
  validation, collection and the success CAS with cancel-intent ordering;
  queued jobs carry a model/backend/runtime-binding fingerprint checked at
  claim; LOADING is persisted; the wheel carries migrations and contracts;
  private modes and sanitised logs. Tests: `tests/core/{test_storelock,
  test_deadlines,test_snapshot,test_loading_state,test_wheel_packaging,
  test_permissions_logging}.py`.
- **W2 (CS-02, CS-03, CS-04, CS-11, CS-17)** — unknown NVML/cgroup/unit
  evidence is fail-closed (`CLEANUP_UNVERIFIED` + quarantine); partially
  started units stay owned and are stopped/verified; every GPU backend resolves
  its dedicated unit/device/endpoint; idle deadline, admission and reclaim run
  under one lock with post-commit confirmation; a real subprocess fixture
  worker proves crash handling and confirmed-vs-unverified stops. Tests:
  `tests/runtime/{test_evidence,test_partial_start,test_binding,test_idle,
  test_fixture_worker,test_units}.py`.
- **W4 (CS-13, CS-21)** — `health()` requires reachable CUDA and the configured
  repo/revision cached; the observed duration bounds `describe()`; `last_health`
  and `runtime_binding()` are exposed; WAV/OGG are validated structurally from
  bytes (real embedded Ogg fixture); upstream `interrupted` stays
  `UPSTREAM_ERROR`. Tests: `tests/backends/`.
- **W3 (CS-06, CS-07, CS-08, CS-12, CS-16)** — artifacts and imports are
  validated from a Core-owned copy (PNG CRC/IDAT, WAV data completeness, GLB
  external URI/extensions, voxel bounds, OGG pages); request bodies stream under
  a byte cap; staging uses stable dirfds; workers get 0400 private input copies;
  delete tombstones then reclaims physically with restart retry and capacity
  accounting; provenance links inputs and inherits `mock`. Tests:
  `tests/core/{test_media_validation,test_body_limits,test_storage_reclamation,
  test_provenance}.py`.
- **W5 (CS-14, CS-15, CS-20)** — Vite proxy targets 8765 and same-origin login
  is tested; LOADING is indeterminate with cancel in every active state; polling
  backs off 2–15 s and pauses when hidden; MCP publishes the exclusive model
  reference, inlines waveform PNGs by content, enforces the real 512 KiB cap,
  and rejects insecure token files. Tests: `mcp/tests/`, `web/src/**/*.test.*`.
- **W6 (CS-19)** — browser evidence requires Chromium and Firefox, process-level
  regressions, real stdio MCP coverage, an OpenAPI operation/status/header
  matrix and CI wiring.  Chromium and Firefox both pass at 1280×900 and
  480×800; the standard suite includes the real stdio MCP subprocess.  The
  matrix found KI-3 (503 without `Retry-After`), fixed in `2f1c805` with a
  regression for MODEL_UNAVAILABLE and DISK_FULL.  KI-4 (documented but
  unreachable `getSession` 403) is an informational contract over-declaration.
  Tests: `tests/integration/{test_process_lifecycle,test_audit_regressions,
  test_openapi_matrix}.py`, `tests/e2e/`.

## Maintainer decisions recorded during remediation

- **Upstream `interrupted`** — the public `ErrorCode` enum is authoritative and
  has no `interrupted`; the adapter keeps mapping the upstream state to
  `UPSTREAM_ERROR` with a sanitised message. `docs/BACKEND_SPEC.md` is updated
  to stop describing a non-contract code. A future contract revision may add
  it through the change procedure.
- **Idempotency equivalence** — the key is the canonical *normalised* request
  (schema defaults applied, agent `interactive` downgraded to `normal`, object
  keys sorted, array order preserved). This is documented in `docs/API_SPEC.md`
  and covered by tests for key order, omitted defaults, and priority rewrite.
- **Physical asset GC** — implemented in W3 rather than deferred; the earlier
  "deferred" note in `docs/PROGRESS.md` was wrong and is corrected.
- **Canonical local port** — API `127.0.0.1:8765`, Vite dev `127.0.0.1:5173`
  proxying `/v1` to 8765; both origins are in the shipped development config.
- **Drain yield** — `Dispatcher.drain` yields after `gather` so completed tasks
  retire through their done callbacks instead of spinning.
- **Private inputs** — `build_plan` copies inputs after the staging directory
  exists and passes 0400 copies to the worker; startup recovery reclaims
  tombstoned objects left by a crash.

## Verification gate

```bash
uv run --locked --no-sync python contracts/validate.py
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
```

Plus the isolated commands in `audit/TEST_RESULTS.md`, the wheel-from-empty-dir
check, and explicit Chromium + Firefox browser results.

## Final gate results

At `f161e81` (after the W6 merge and the 503 header correction):

- `contracts/validate.py`: **OK**.
- `uv run --locked --no-sync pytest -q`: **583 passed, 4 skipped**; the four
  skips are the opt-in browser cases.
- `CREATION_BROWSER_TESTS=1`: **4 passed** — Chromium and Firefox at both
  1280×900 and 480×800.
- `(cd mcp && uv run --locked --no-sync pytest -q)`: **123 passed**.
- `(cd web && npm run typecheck && npm run build && npm test)`: **54 passed**.
- Wheel built, unpacked into a temporary directory and run from an empty
  working directory: migration, one mock job and `studio.core.config digest`
  from stdin all succeeded.
- `ruff --select F821`: clean.  The repository-wide default `ruff check` still
  reports the pre-existing FastAPI `B008` and blind-except patterns; no new
  `F821` remains and CI does not run that ad hoc rule set.

Still unverified: A16 real GPU/NVML/systemd measurements, real Stable Audio
qualification, GitHub Actions execution, and product-specific MCP clients.
`systemd-analyze verify ops/runtime/creation-gpu-worker.service` remains a
static-only check because the example worker executable is not installed.

## Independent re-audit (58e1d50) — R01–R10

The re-audit reports are preserved under `audit/recheck-58e1d50/`.  Findings
and the integration map live in `tests/integration/RECHECK_REGRESSIONS.md`.

| Finding | Correction | Regression evidence |
|---|---|---|
| R01 managed cold start | stopped dedicated unit is a valid `ready` cold state; Runtime starts exactly one unit; authenticated health/cache/revision precedes load; dynamic schema refresh is separate from the execution digest | `tests/integration/test_recheck_regressions.py`, `tests/core/test_managed_cold_start.py` |
| R02 binding preflight | unit/device/endpoint mismatch refuses before `Runtime.start`; no unit start/stop/reclaim or health request; CPU control plane stays up | `tests/core/test_binding_validation.py`, integration R02 cases |
| R03 execution admission | the latest sample is re-evaluated before cold start/warm reuse/post-stop replacement; start/load/run stay 0; Core requeues `AdmissionWithdrawn` | `tests/runtime/test_execution_admission.py`, `tests/core/test_execution_withdrawal.py` |
| R04 stop attribution | pre-stop cgroup completeness is retained; residual compute without attribution → `CLEANUP_UNVERIFIED`/`QUARANTINED`; clean restart recovers | `tests/runtime/test_stop_attribution.py` |
| R05 writer contention | the claim deadline is guarded after `BEGIN IMMEDIATE` and before COMMIT; expired publication rolls back to `FAILED/TIMEOUT` with zero assets/files | `tests/core/test_publication.py`, `tests/integration/test_recheck_regressions.py` |
| R06 capacity | one reservation ledger covers objects, staging, incoming, private inputs and pending writes; concurrent writers cannot over-commit | `tests/core/test_storage_capacity.py`, integration R06 cases |
| R07 preview-only | result roles/parents/preview kinds are validated before publication; preview-only → `FAILED/ARTIFACT_INVALID` with zero assets | `tests/core/test_publication.py`, integration R07 cases |
| R08 PNG layout | scanline/Adam7 row lengths and filter bytes are validated from the bounded inflate stream; empty/short/extra rows are rejected | `tests/core/test_media_validation.py` |
| R09 legacy rows | stored model digest is compared before a NULL-fingerprint row may adopt the current snapshot; changed definition fails closed with zero executions | `tests/core/test_snapshot.py`, integration R09 cases |
| R10 session/provenance | `GET /v1/session` enforces the declared `session` scope (200/401/403); unknown parent audit uses a safe reason without the adapter path | `tests/integration/test_openapi_matrix.py`, `tests/core/test_provenance.py` |

Recheck gate at `77fe395` + the KI-5 test correction:

- `contracts/validate.py`: **OK**
- standard pytest: **689 passed, 4 skipped**
- MCP: **123 passed**
- web typecheck/build/tests: **54 passed**
- browser: **4 passed** (Chromium/Firefox × 1280×900/480×800)
- wheel from an empty directory: migration, one mock job and digest OK

A16 real GPU/systemd, real Stable Audio qualification, GitHub Actions
execution and product-specific MCP clients remain unverified operator gates.
