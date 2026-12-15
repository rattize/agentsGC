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

## Independent re-audit (2f601bc) — S01–S09

The third re-audit reports are preserved under `audit/recheck-2f601bc/`.  The
audited implementation is `2f601bc`; the remediation base is `2cc8c6a` (all
R01–R10 fixes plus the audit record).  Findings and the integration map live in
`tests/integration/RECHECK2_REGRESSIONS.md`.

| Package | Findings | Branch | State |
|---|---|---|---|
| G1 Runtime/Core ownership | S02, S03, S04, S07 | `fix/g1-ownership` | merged (`eda2ff9`) |
| G2 HTTP readiness / capability | S01, S06 | `fix/g2-capability` | merged (`1bdd97e`) |
| G3 storage / deadline / PNG | S05, S08, S09 | `fix/g3-store-media` | merged (`efb4312`) |
| G4 integration QA | S01–S09 regressions and release gate | `fix/g4-qa` | merged (`2e468f2`) |
| Core integration fixes | CPU health in the capability refresh; claim-bounded `SQLITE_BUSY` | `main` | `003f9df`, `b8e030c` |

| Finding | Correction | Regression evidence |
|---|---|---|
| S01 delayed readiness | managed start waits in a bounded, cancellable `readiness_seconds` window (default 5 s, also bounded by the claim minus 1 s); only transport refusals retry; missing credentials, 401/403 and degraded services fail immediately; one load and one generate POST, and no generate retry after an uncertain acknowledgement | `tests/backends/test_stable_audio_readiness.py`, `tests/integration/test_recheck2_regressions.py` (S01) |
| S02 non-loopback binding | Core preflight rejects any non-loopback endpoint before `Runtime.start`; a refused start marks the GPU backends invalid, skips their probes and keeps the CPU control plane serving | `tests/core/test_startup_wiring.py`, `tests/core/test_binding_validation.py`, integration S02 |
| S03 GPU identity | global `device_uuid` must equal every GPU binding UUID; Runtime re-checks it at start and per GPU plan before any lock/unit action; no multi-GPU support | `tests/runtime/test_binding.py`, `tests/core/test_startup_wiring.py`, integration S03 |
| S04 stop attribution | historical known PIDs are separated from this stop's completeness; the pre-stop freshness flag is reset before every stop and residual compute is excused only after a trustworthy current read, otherwise quarantine | `tests/runtime/test_stop_attribution.py`, integration S04 |
| S05 capacity across rename | a written temp stays in the reservation ledger until the rename settles; `usage()` counts settled objects, intake, staging and quarantine; `usage() + reserved_bytes` never exceeds the budget across a concurrent scan/rename | `tests/core/test_storage_capacity.py`, integration S05 |
| S06 observed capability | `Container.refresh_catalog()` publishes `describe()`/`last_health` after `runtime.execute` with no probe, unit action or `/v1/backends` read; an over-limit submit is 422 and MCP sees the same document | `tests/core/test_capability_refresh.py`, `tests/e2e/test_mcp_stdio.py`, integration S06 |
| S07 missing sample | a missing/incomplete sample before any unit start/load/run is `AdmissionWithdrawn("gpu_offline")`; Core requeues and a persistent outage reaches `RESOURCE_WAIT_EXPIRED` with zero side effects | `tests/runtime/test_withdrawal_requeue.py`, integration S07 |
| S08 busy timeout | publication bounds SQLite's busy timeout by the remaining claim time (≤ 5 s ceiling); an expired busy/locked error becomes `CommitExpired` → `FAILED/TIMEOUT` with zero assets, and cancel ordering is unchanged | `tests/core/test_deadlines.py`, integration S08 |
| S09 PNG palette/deflate | colour type 3 requires a valid `PLTE` before the first IDAT; `zlib.error` is `InvalidMedia` (import 422, generated `FAILED/ARTIFACT_INVALID`); valid indexed and Adam7 images still pass | `tests/core/test_media_validation.py`, integration S09 |

Integration notes:

- The audit diagnostic `audit/recheck-2f601bc/verify.py` aborts where it
  asserts the old defect (for example a 4 s submit returning `202`); its exit
  status is not acceptance.  The corrected outcomes are asserted by
  `tests/integration/test_recheck2_regressions.py` (19 cases).
- The S05 audit barrier monkeypatches `_finalise_temp` with the old positional
  signature; the corrected ledger assertions are used instead.
- The S08 core test failed once in a loaded full-suite run because SQLite
  returned `SQLITE_BUSY` microseconds before the monotonic guard.  A
  claim-bounded wait now raises `CommitExpired` directly; the test passed 20
  consecutive runs after the change.

Recheck gate at `b8e030c` (+ docs):

- `contracts/validate.py`: **OK**
- standard pytest: **758 passed, 4 skipped** (two consecutive full runs)
- MCP: **123 passed**
- web typecheck/build/tests: **54 passed**
- browser: **4 passed** (Chromium/Firefox × 1280×900/480×800)
- real stdio MCP: **3 passed**
- wheel from an empty directory: migration, one mock job and digest OK

A16 real GPU/NVML/systemd, a real Stable Audio instance, GitHub Actions
execution and product-specific MCP clients remain unverified operator gates.

## Independent re-audit (0d9a9ea) — T01–T06

The fourth re-audit reports are preserved under `audit/recheck-0d9a9ea/`.  The
audited implementation is `0d9a9ea`.  Base for this package: `fe561d7` (the W1
Core ownership/shutdown, W2 staging budget, W3 readiness/qualification and W4
lane/progress merges `4d42bfb`, `421e5c2`, `63199fb`, `db86c13`).  Branch:
`fix/r3-qa`; package commit `7b841ca` (tests and map), followed by this record.
Findings and the integration map live in
`tests/integration/RECHECK3_REGRESSIONS.md`.

| Package | Findings | Branch | State |
|---|---|---|---|
| W1 Core ownership / shutdown I/O | T01, T04 publication hook, T05 tick, T06 success marker | `fix/r3-core` | merged (`4d42bfb`) |
| W2 staging output budget | T02 | `fix/r3-storage` | merged (`db86c13`) |
| W3 readiness / qualified capability | T03, T04 | `fix/r3-backend` | merged (`63199fb`) |
| W4 CPU lane / progress | T05, T06 | `fix/r3-runtime` | merged (`421e5c2`) |
| W5 integration QA | T01–T06 regressions and release gate | `fix/r3-qa` | `7b841ca` + this record |

| Finding | Correction | Regression evidence | Before → after (fixture) |
|---|---|---|---|
| T01 stale writer after hand-off | every store mutation is gated by `StoreOwnership`; the dispatcher tracks collection/placement/private-input I/O and holds the data-root lock until it ends; publication is aborted once the lock is released | `tests/integration/test_recheck3_regressions.py` (publication, collection, preparation barriers), `test_process_lifecycle.py::test_graceful_shutdown_hands_off_without_a_stale_writer`, `tests/core/test_store_ownership.py`, `tests/core/test_storelock.py` | audit: old thread committed `POST_PROCESSING→SUCCEEDED` and 2 asset rows after the next owner acquired the lock → now `StoreOwnershipLost`, rows/files byte-identical, and a real second process starts only after a graceful shutdown while the writer is still blocked |
| T02 output exceeds the store budget | the adapter output gate reserves against the shared ledger before the first byte; failure/cancel/restart release and reclaim | `test_audit_budget_rejects_the_mock_output_with_zero_fragments`, `test_exact_fit_mock_generation_succeeds_and_settles`, `test_concurrent_upload_and_generation_with_private_inputs_stay_in_budget`, `test_failure_cancel_and_restart_reclaim_the_staging_budget`, `tests/core/test_storage_capacity.py` | audit: cap 100 B, usage 255 B, reserved 0, later `DISK_FULL` → now `FAILED/DISK_FULL` before any byte, 0 assets/fragments, sampled `usage+reserved <= 100`; exact 510 B fit and a 760 B concurrent peak both stay inside |
| T03 readiness deadline and auth termination | one monotonic deadline bounds each GET and the load decision; a non-200 health is preserved and the catalogue is not requested; only `ConnectError`/`ConnectTimeout` retry | `test_slow_health_crossing_the_window_never_loads_or_generates`, `test_slow_models_crossing_the_window_never_loads_or_generates`, `test_auth_denial_then_catalogue_disconnect_is_one_health`, `test_read_timeout_during_readiness_is_not_retried`, `test_cancellation_during_a_slow_health_response_is_terminal`, `test_success_inside_the_window_loads_and_generates_once`, `tests/backends/test_stable_audio_readiness.py` | audit: 50 ms window, 150 ms health → load at 151 ms and generate 1; 401 then catalogue disconnect → health/models 5/5 → now health=1, models=0, load/generate=0/0, `MODEL_UNAVAILABLE`; a success inside the window still yields one load, one generate and a valid WAV |
| T04 failed generation loses the observed capability | the observed capability is published in a `finally` around `runtime.execute`, so a failed generate still refreshes the registry; a failed load clears `qualified` and keeps 30 s | `test_failed_generation_after_a_qualified_load_keeps_the_observed_maximum`, `test_failed_load_keeps_the_configured_maximum`, `tests/e2e/test_mcp_stdio.py::test_mcp_reports_the_qualified_maximum_after_a_failed_generation`, `tests/core/test_capability_refresh.py` | audit: REST max 30, adapter 3, 4 s submit 202 → now REST and real stdio MCP `get_model` both 3/3, 4 s submit 422 `INVALID_INPUT` on both surfaces, one load/generate and one unit start; a failed load keeps 30 and still accepts 4 s |
| T05 GPU stop blocks the CPU lane | CPU claim/execute/finish/cancel run before the GPU gate and cancellation runs in its own task; the GPU lane is a background tick; a CPU fence bypasses the GPU lock | `test_two_cpu_jobs_and_a_cpu_cancel_settle_while_a_gpu_stop_is_held`, `test_a_quarantining_gpu_stop_does_not_block_the_cpu_lane`, `tests/core/test_dispatch_lanes.py`, `tests/runtime/test_lane_independence.py` | audit: CPU job `QUEUED` for the held 1.25 s → now two CPU jobs `SUCCEEDED`, a third `CANCELLED`, GPU stays `CANCELLING`, the next GPU job `QUEUED` and `start_calls == 1`; a failing stop yields `CLEANUP_UNVERIFIED`/`QUARANTINED` while CPU work continues |
| T06 stage changes bypass 1 Hz and success leaves a marker | the normal-progress limit is per fence regardless of stage; genuine state transitions are immediate; every terminal/requeue/claim clears the fence history | `test_stage_changes_in_one_fixed_tick_are_rate_limited`, `test_loading_and_running_are_immediate_and_stale_fences_are_rejected`, `test_success_failure_and_cancel_leave_no_progress_marker`, `tests/core/test_progress.py`, `tests/core/test_progress_lifecycle.py` | audit: accepted 4/4, revision +4, retained marks 1 → now accepted 1/4, revision +1, marks 0; LOADING/RUNNING immediate; stale fences rejected; success/failure/cancel/requeue leave no marker |

Integration notes:

- The audit diagnostic `audit/recheck-0d9a9ea/verify.py` exits **1** and aborts
  where it asserts the old defect: `publication_after_shutdown` at
  `result['assets']` (the old writer raised `StoreOwnershipLost` and published
  0 assets), `unreserved_staging` at `peak['usage']` (the job failed
  `DISK_FULL` before execution), and `slow_readiness` at `times['load']` (no
  load was sent).  The corrected observations printed before those aborts:
  `health=1, models=0, load/generate=0/0, code=MODEL_UNAVAILABLE`;
  `REST max=3.0, adapter max=3.0, 4s submit=422`;
  `CPU submission while owned GPU stop is held: SUCCEEDED`;
  `progress in one clock tick: accepted=1/4, revision increased by 1; final=SUCCEEDED, retained marks=0`.
  The exit status is not acceptance; the outcomes above are asserted by tests.
- T01's process case adds two test-only helper seams:
  `CREATION_TEST_PUBLISH_BARRIER` holds the real success CAS in the child and
  `CREATION_TEST_SHUTDOWN_FILE` triggers uvicorn's graceful lifespan shutdown.
  The helper runs uvicorn on a worker thread (the parent reads the ready line),
  so uvicorn's own SIGTERM handler is not installed there; the file is the
  equivalent operator action for the fixture.  The SIGKILL and second-Core
  process tests are preserved unchanged.
- Every T01–T06 measurement uses fixtures: a fake dedicated unit, a fake NVML
  observer, an `httpx.MockTransport` upstream and temporary SQLite/storage.
  No physical GPU, NVML, systemd unit, model weight, network service or real
  Stable Audio instance was touched.  The T02 byte counts and the T05 stop are
  therefore fixture measurements, not physical disk/GPU measurements.

### Gate at `7b841ca` (+ this record)

- `contracts/validate.py`: **OK**.
- `uv run --locked --no-sync pytest -q`: **831 passed, 4 skipped**, 243.01 s.
  The four skips are the opt-in browser cases.
- `(cd mcp && uv run --locked --no-sync pytest -q)`: **123 passed**, 5.23 s.
- `(cd web && npm run typecheck && npm run build && npm test)`: typecheck and
  production build OK, **54 tests passed**.
- `CREATION_BROWSER_TESTS=1 ... pytest tests/e2e/test_browser_smoke.py -q`:
  **4 passed**, 59.26 s — Chromium 1280×900, Chromium 480×800, Firefox
  1280×900, Firefox 480×800.
- `pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py`:
  **6 passed**, 9.05 s (four real stdio MCP cases, including the new T04 case,
  and two wheel cases).
- Wheel: built and unpacked into a temporary directory, then run from an empty
  working directory; migration, one mock job (`SUCCEEDED`, artifacts present)
  and the config digest (64 hex) succeeded (`tests/core/test_wheel_packaging.py`).
- `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`:
  **clean**.
- `python audit/recheck-0d9a9ea/verify.py`: exit 1 (old-defect aborts); corrected
  observations recorded above.
- The new T01–T06 file plus the process hand-off case passed three consecutive
  runs (21 + 1 cases) with no flake.

### Remaining work and operator gates

- No application defect was found by this QA package.  Two observations while
  authoring the regressions were test-fixture corrections, not product defects:
  the collection barrier legitimately leaves placed objects for the next owner
  to quarantine (the test now asserts that), and the concurrent T02 peak
  includes the private input copy, the stored input object, the staged output
  and the placement reservation (the budget was raised to the measured 760 B).
- Unverified operator gates: A16 real GPU/NVML/systemd measurements, a real
  Stable Audio instance and real credentials, GitHub Actions execution,
  product MCP clients (OpenCode/Codex/Claude Code), real SSH/TLS and a physical
  `ENOSPC`/power-loss recovery exercise.  None is claimed by this record.


### Final merged gate at `2bac20c`

The W1–W4 merges (`db86c13`, `63199fb`, `421e5c2`, `4d42bfb`), the T03
integration assertion correction (`fe561d7`), the T01–T06 decisions
(`194cbf5`) and the W5 QA merge (`2bac20c`) were re-run on the same HEAD:

- `contracts/validate.py`: **OK**.
- `uv run --locked --no-sync pytest -q`: **831 passed, 4 skipped** (241.81 s).
- MCP: **123 passed**; web typecheck/build **OK**, **54 tests passed**.
- Browser (Chromium/Firefox × 1280×900/480×800): **4 passed**.
- Real stdio MCP + wheel packaging: **6 passed**.
- `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`:
  **clean**.

The four skips are the opt-in browser cases, executed separately above.  The
audit diagnostic `audit/recheck-0d9a9ea/verify.py` still exits 1 at its
old-defect assertions; the corrected observations are recorded above and are
asserted by `tests/integration/test_recheck3_regressions.py`.

## Independent re-audit (2bac20c) — U01–U06

The fifth re-audit reports are preserved under `audit/recheck-2bac20c/`.  The
audited implementation is `2bac20c` (audit HEAD `e5e0b10`).  Base for this
package: the three remediation merges `5a4d2ce` (worker), `3a7249e`
(backends) and `36023fd` (core), plus the QA expectation corrections
`accf0dc`/`81ad9fa`.  Branch: `fix/r4-qa`; package commit `ff08723`, with
the Stable Audio exact-fit follow-up `7101400` (this record follows in the docs
commit).  Findings and the integration map live in
`tests/integration/RECHECK4_REGRESSIONS.md`.

| Package | Findings | Branch | State |
|---|---|---|---|
| Core hand-off / progress / DB loop | U01, U05, U06 | `fix/r4-core` | merged (`36023fd`) |
| Backends readiness / qualified bound | U03, U04 | `fix/r4-backend` | merged (`3a7249e`) |
| Worker native staging budget | U02 | `fix/r4-worker` | merged (`5a4d2ce`) |
| Integration QA | U01–U06 regressions and release gate | `fix/r4-qa` | this record |

| Finding | Correction | Regression evidence | Before → after (fixture) |
|---|---|---|---|
| U01 stale writer after hand-off | the final ownership check and SQL `COMMIT` run inside a process-wide `commit_guard`; `Container.release_store` takes the same guard before deactivating ownership and releasing the `flock`; `Dispatcher._io` tracks publication, claim, expiry, recovery and collection/copy I/O, and `close` waits past the grace until the real writer ends | `test_recheck4_regressions.py::test_final_commit_guard_keeps_the_store_until_the_writer_ends`, `test_collection_past_a_short_shutdown_grace_keeps_the_store`; preserved T01 cases and the real-process graceful hand-off/SIGKILL/second-Core cases | audit: the old thread committed `POST_PROCESSING→SUCCEEDED` and published 2 assets after the next owner took the lock; a collection past the 0.1 s grace deleted 2 staging files under the next owner → now a second `Container` gets `StoreLocked` while the real `COMMIT`/copy is held, the writer finishes before hand-off, the next owner sees no post-hand-off change, and the recovered job is `INTERRUPTED` with old staging reclaimed |
| U02 native child exceeds the store budget | `spawn_worker` is the supported native boundary: the staging gate reserves the whole output quota before the child starts, the child gets `RLIMIT_FSIZE` in its own process group, a monitor kills a tree that grows past the quota, and the wrapper settles the ledger and raises `DISK_FULL`; a raw `create_subprocess_exec` bypass is charged by `usage()` and rejected at collection | `test_native_worker_over_budget_fails_disk_full_with_zero_fragments`, `test_raw_subprocess_bypass_is_charged_and_rejected_at_collection`, `test_native_worker_exact_fit_settles_and_publishes`, `test_stable_audio_exact_fit_settles_inside_the_budget`; preserved T02 mock exact-fit/concurrent/cancel/restart and Stable Audio normal paths | audit: cap 64 B, raw child usage 101 B, reserved 0, later `DISK_FULL` → now a `spawn_worker` child writing 101 B is `FAILED/DISK_FULL`, zero assets/fragments, sampled `usage+reserved <= 64`; a valid 79 B child plus its 79 B placement fits exactly in 158 B, a normal Stable Audio WAV plus its placement copy fits exactly in `2 x 4044 B`, and the raw bypass is documented as not stopped mid-write but is charged (101 B) and rejected at collection with zero assets |
| U03 readiness window does not bound the whole body/retry | one monotonic deadline bounds the complete HTTP exchange including body reads; the deadline is checked before every retry GET and before the load decision | `test_real_loopback_slow_body_ends_readiness_near_the_window`, `test_real_loopback_persistent_refusal_sends_one_health`; preserved T03 slow health/models, 401/403, read timeout and cancellation; the real loopback success case is a strict `xfail` for the Backends header defect below | audit: 120 ms window, trickled body took 0.285 s, one `/health`; 35 ms window sent a second `/health` at 35.6 ms → now the loopback body ends at ~0.12 s with only `/health`, no `/models`/load/generate; the 35 ms persistent refusal sends exactly one `/health`; a success inside the window still performs one load and one generate once the header defect is fixed |
| U04 a degraded probe widens the qualified bound | the `/health` observation is probe-local; only a fully `ok` probe or a successful load publishes the value and qualification together | `tests/e2e/test_mcp_stdio.py::test_mcp_keeps_the_qualified_bound_when_a_reprobe_is_degraded`, `test_mcp_reports_the_configured_bound_after_a_failed_load`; preserved T04 integration and stdio cases | audit: REST max/default 3/3 → 20/10, 4 s 422 → 503, adapter `qualified=True` → now after a health 20 s + catalogue 503 re-probe REST and the real stdio MCP still advertise 3/3, a 4 s submit is 422 while healthy and 503 while degraded (never accepted), a fully ok re-probe publishes 20/10 over both surfaces, a failed load keeps 30/10 unqualified and still accepts 4 s, and reading `get_model` adds no probe/start |
| U05 another job's marker expiry deletes a fresh marker | marker expiry, the throttle decision, the write and terminal cleanup are one critical section; the marker lock is taken inside the SQLite write transaction | `test_marker_expiry_is_serialised_with_a_fresh_update`; preserved T06 cases | audit: the same fence accepted two ordinary updates and revision +2 → now A's fresh update waits for B's paused expiry, is accepted exactly once, the second same-tick update is refused, revision +1; `PREPARING→LOADING→RUNNING` transitions are immediate; failure and requeue leave no marker |
| U06 SQLite writer wait blocks the API loop | wait-deadline expiry, lane claims and recovery writes run in the tracked worker-thread lane; a busy writer defers the tick instead of stalling the loop | `test_tick_and_loop_stay_responsive_during_sqlite_writer_contention`; preserved S08 busy-writer cases | audit: a 20 ms callback ran after 0.431 s → now with a real `BEGIN IMMEDIATE` held ~0.4 s the callback runs well under 0.15 s, the real tick waits off-loop and completes after release; three holds exceed the 1 s claim deadline, so the paused publication still settles `FAILED/TIMEOUT` with zero assets/files |

### Reproduce.py observations

`PYTHONPATH=. uv run --locked --no-sync python audit/recheck-2bac20c/reproduce.py`
exits **1** at its first old-defect assertion (`commit_after_final_check` line
125).  The exit status is not acceptance.  Running the diagnostic checks
individually gives:

- U01 commit: aborts at the old-defect assertion; the second owner cannot
  acquire while the writer is held, so the diagnostic's "new owner already
  owns" premise no longer holds.
- U01 collection: `FileNotFoundError` when it tries to list the staging tree
  after shutdown; the fixed Core has already removed it only after the copy
  ended (the audit expected it to survive under the next owner).
- U02 raw bypass: prints
  `cap=64, usage=101, reserved=0; FAILED/DISK_FULL, assets=0` — the raw child is
  charged and rejected at collection (documented residual), not stopped
  mid-write.
- U03 slow body, U03 refusal, U04, U05 and U06 abort where they assert the old
  defect (late body, two `/health` GETs, widened 20/10 bound, two accepted
  updates, 0.431 s callback).  The corrected outcomes are the integration/e2e
  assertions listed above.

### Gate at `fix/r4-qa`

- `UV_OFFLINE=1 uv run --locked --no-sync python contracts/validate.py`:
  **OK** (OpenAPI, shared schemas/examples, transitions, MCP mapping, stub).
- `UV_OFFLINE=1 uv run --locked --no-sync pytest -q`: **863 passed, 4 skipped,
  1 xfailed**, 241.81 s.  The four skips are the opt-in browser cases; the
  xfail is the strict Backends header defect below.
- `(cd mcp && UV_OFFLINE=1 uv run --locked --no-sync pytest -q)`: **123
  passed**, 5.23 s.
- `(cd web && npm run typecheck && npm run build && npm test)`: typecheck and
  production build **OK** (Vite 500 kB chunk warning only), **54 tests
  passed**.
- `CREATION_BROWSER_TESTS=1 ... pytest tests/e2e/test_browser_smoke.py -v`:
  **4 passed**, 59.24 s — Chromium 1280×900, Firefox 1280×900, Chromium
  480×800, Firefox 480×800.
- `pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py`:
  **8 passed**, 12.55 s (six real stdio MCP cases including the two new U04
  cases, and two wheel cases).
- Wheel: built and unpacked into a temporary directory, then run from an empty
  working directory; migration, one mock job (`SUCCEEDED`, artifacts present)
  and the config digest (64 hex) succeeded (`tests/core/test_wheel_packaging.py`).
- `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests
  contracts audit`: **clean**.
- U06 contention/deadline case: three separate reruns plus three internal
  0.4 s writer holds each, all green.

### Newly found application defect (owner: Backends)

`studio/backends/stable_audio/__init__.py::_execute` reuses the POST request
headers (including `Content-Length`) for `_poll`, `_cancel_upstream`,
`_metadata` and `_download`.  A GET with a non-zero `Content-Length` and no
body is rejected by `h11` before it leaves the client:

```text
h11._util.LocalProtocolError: Too little data for declared Content-Length
```

Reproduction: real app + real `StableAudioAdapter`, replace its client with a
real `httpx.AsyncClient` pointed at a loopback Stable Audio fixture, then run
`adapter.load(plan)` and `adapter.run(plan, emit)`.  `/health`, `/models`,
`/models/load` and `/audio/generate` succeed; the first `GET /jobs/{id}` raises
the error and the job settles `FAILED/WORKER_CRASH`.  The audit's MockTransport
success case never exercises real HTTP framing.  The U03 success regression is
a strict `xfail` until the header scope is fixed; it will XPASS (and fail the
strict marker) when the Backends owner corrects it.  No application file was
edited by this QA package.

### Fixtures versus physical measurements and unverified operator gates

Every U01–U06 measurement uses fixtures: a fake dedicated unit, a fake NVML
observer, an `httpx.MockTransport` or a loopback HTTP fixture, temporary SQLite
and a temporary data root.  The U02 byte counts are configured-ledger and
temporary-filesystem measurements, not physical disk measurements; the U06
writer hold is a temporary SQLite file, not a power-loss test.

Unverified operator gates (none claimed by this record): A16 real
GPU/NVML/systemd measurements, a real Stable Audio instance and real
credentials, a physical `ENOSPC`/power-loss recovery exercise, GitHub Actions
execution, product MCP clients (OpenCode/Codex/Claude Code) and real SSH/TLS.
The U02 raw-subprocess bypass remains a documented residual until the internal
worker boundary is changed by its owners.

### KI-6 fix and final merged gate

KI-6 is resolved by `f7d3521`: `_execute` keeps `Content-Type`/`Content-Length`
on the generate POST and passes only the authentication headers to the
body-less `GET /jobs`, cancel, metadata and download requests.  The strict
`xfail` was removed; the real-loopback U03 success regression now passes with
one health, one catalogue, one load, one generate and a valid RIFF/WAVE.

Final gate on the merged tree (code `210ad7f` plus the KI-6 test update):

- `contracts/validate.py`: **OK**.
- `uv run --locked --no-sync pytest -q`: **864 passed, 4 skipped** (245.08 s);
  the four skips are the opt-in browser cases.
- MCP: **123 passed**.
- web typecheck/build: **OK**; **54 tests passed**.
- Browser (Chromium/Firefox × 1280×900/480×800): **4 passed**.
- Real stdio MCP + wheel packaging: **8 passed** (six stdio cases including
  the two U04 cases, two wheel cases).
- `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests
  contracts audit`: **clean**.
- `audit/recheck-2bac20c/reproduce.py` still exits 1 at its old U01 assertion
  (`new.ownership.owned` after hand-off); the corrected outcomes are asserted
  by `tests/integration/test_recheck4_regressions.py` and the owner suites.

## Independent re-audit (210ad7f) — V01–V07

The sixth re-audit reports are preserved under `audit/recheck-210ad7f/`.
Audited implementation: `210ad7f` (audit HEAD `82184b0`).  Base for this
package: `7818819` (the three remediation merges `fef7734` worker, `f0d8332`
backends, `c0f13ba` core, plus the framed U02 test update).  Branch:
`fix/v5-qa`; test/map commit `9fd424e`, followed by this record.  Findings and
the integration map live in `tests/integration/RECHECK5_REGRESSIONS.md`.

| Package | Findings | Branch | State |
|---|---|---|---|
| Core store I/O / GPU recovery / deadlines / progress | V01, V04, V05, V07 | `fix/r5-core` | merged (`c0f13ba`) |
| Native worker output / descendant reaping | V02, V03 | `fix/r5-worker` | merged (`fef7734`) |
| Backends load qualification | V06 | `fix/r5-backend` | merged (`f0d8332`) |
| Integration QA | V01–V07 regressions and release gate | `fix/v5-qa` | `9fd424e` + this record |

| Finding | Correction | Regression evidence | Before → after (fixture) |
|---|---|---|---|
| **V01** cancelled import writes after hand-off | `StoreIO` is owned by `Container` and shared by the dispatcher and `POST /v1/assets`; the import's real thread and upload-temp cleanup are tracked, and shutdown waits past the cancel grace until the worker really ends before releasing the root | `test_recheck5_regressions.py::test_cancelled_import_is_held_until_shutdown_releases_the_store`; preserved U01/T01 publication, collection, preparation and real-process hand-off cases | audit: a cancelled upload created an object directory after the next owner acquired the lock → now a second `Container` gets `StoreLocked` while the import thread is held, shutdown waits, the import ends before hand-off, and the next owner sees no post-hand-off object/row change |
| **V02** native output exceeds the aggregate budget | `spawn_worker` reserves the whole fence quota before the child starts, makes `plan.staging` read-only, streams framed artifacts through `CREATION_WORKER_OUTPUT_FD`, checks every frame before reading its payload, and moves accepted files into staging only after the group is reaped | `test_native_two_frames_never_exceed_the_cap_on_disk_or_ledger`, `test_native_79_byte_artifact_and_placement_fit_158`, `test_native_output_upload_and_placement_share_one_budget`, `test_native_child_direct_write_is_denied_before_writing`; preserved U02/T02 and `tests/backends/test_native_worker_budget.py` | audit: cap 64 B, filesystem 96 B, ledger 64 B, staging reclaimed later → now `FAILED/DISK_FULL`, zero assets/fragments, independent filesystem and ledger never exceed 64 B; a valid 79 B artifact plus its 79 B placement fits exactly in 158 B; native output + upload + private input + placement stay within 600 B; a direct write gets `EACCES` before a byte exists |
| **V03** descendant mutates staging after `wait()` | the wrapper reaps the leader first, then every process-group/session member, before restoring modes, moving output, removing staging or settling the reservation; cleanup/cancel use the same group stop | `test_wait_reaps_descendant_before_releasing_the_fence`, `test_cleanup_reaps_descendant_before_releasing_the_fence`; preserved T01 and `tests/backends/test_native_worker_budget.py` descendant cases | audit: 48 B written after `wait()`, reservation release and staging cleanup → now `wait()` does not return until the descendant is gone, reservation 0 B, staging removed, releasing the descendant cannot recreate it, and an unrelated process is never signalled |
| **V04** one SQLITE_BUSY loses the GPU slot | recovery releases every held slot and audits inside the tracked store-I/O lane *before* clearing `_gpu_quarantined`/`_quarantined_jobs`; a busy error returns and the next tick retries | `test_gpu_recovery_retries_after_sqlite_busy`; `tests/core/test_dispatch.py`, `tests/core/test_store_ownership.py` | audit: runtime IDLE, slot still occupied after 3 ticks, next job QUEUED → now the first release returns `SQLITE_BUSY`, the slot/quarantine stay held, after the writer releases three ticks free `gpu:0` and the next GPU job is admitted and `SUCCEEDED` |
| **V05** deadline write blocks the event loop | timeout intent and terminal writes run through the shared store-I/O tracker; a contended writer waits in a worker thread while the loop serves API requests; a persisted cancel still wins | `test_timeout_write_keeps_a_loopback_get_responsive`; preserved U06/S08 cases | audit: a 20 ms callback ran after 0.437 s → now with a real `BEGIN IMMEDIATE` held ~0.4 s a real loopback `GET /v1/jobs/{id}` answers in <0.15 s, and after release the job is `FAILED/TIMEOUT` with zero assets/files; a cancel persisted before the deadline settles `CANCELLED` |
| **V06** a degraded probe inherits a successful load's qualification | a successful load qualifies only the snapshot its own readiness probe produced; a concurrent diagnostic keeps its own snapshot unqualified while the published bound stays the load's observed 3 s | `test_successful_load_does_not_qualify_a_concurrent_degraded_probe`; `tests/e2e/test_mcp_stdio.py::test_mcp_parity_while_a_successful_load_and_a_degraded_probe_overlap`; preserved U04/T04 cases | audit: published bound 3, diagnostic bound 20, `qualified=True` → now published bound 3/3, `adapter.qualified` true, `last_health["max_duration"] == 20` with `qualified is False`; REST and the real stdio MCP agree before and after the load, and reading `get_model` adds no probe/start |
| **V07** ordinary progress clusters after a writer wait | the monotonic clock is sampled after the SQLite writer lock and marker lock are held, immediately before the 1 Hz decision; state transitions remain immediate and terminal/requeue paths clear markers | `test_progress_after_writer_wait_is_one_write`; preserved U05/T06 cases | audit: two ordinary writes after release, revision +2 in ~1 ms → now the clock is not sampled while the writer is held, two ordinary updates persist exactly one row/revision +1, `LOADING`/`RUNNING` are immediate and a terminal failure leaves no marker |

### Reproduce.py observations

`PYTHONPATH=. UV_OFFLINE=1 uv run --locked --no-sync python
audit/recheck-210ad7f/reproduce.py` exits **1** at its first old-defect
assertion (`upload_after_handoff`, line 77, `len(after - before) == 1`).  The
exit status is not acceptance.  Running the checks individually gives:

- V01: aborts at line 77 because no object directory appears after the
  hand-off; the corrected shutdown/hand-off behaviour is asserted by the V01
  regression.
- V02: the direct-write child is denied (`PermissionError` on staging) and the
  parent reads EOF, so the diagnostic aborts at line 105 (`int(b"")`).  The
  corrected `DISK_FULL`/zero-fragment/≤64 B outcome is asserted by the V02
  regressions.
- V03: aborts with `TimeoutError` waiting for `finished`; the descendant was
  reaped, so releasing it cannot recreate staging.
- V04: aborts at line 177 (`_quarantined_jobs == {stuck}`); the fixed recovery
  cleared the pending set and freed the slot.
- V05: aborts at line 211 (`elapsed > 0.25`); the loopback request stayed
  responsive while the writer was held.
- V06: aborts at line 243 (expects `qualified=True` for the 20 s diagnostic);
  the fixed snapshot is unqualified.
- V07: aborts at line 278 waiting for the first clock read while the writer is
  held; the fixed code samples the clock only after the writer lock.

### Gate at `fix/v5-qa` (`9fd424e` + this record)

- `UV_OFFLINE=1 uv run --locked --no-sync python contracts/validate.py`: **OK**
  (OpenAPI, shared schemas/examples, transitions, MCP mapping, stub).
- `UV_OFFLINE=1 uv run --locked --no-sync pytest -q`: **895 passed, 4 skipped**,
  260.61 s.  The four skips are the opt-in browser cases.
- `(cd mcp && UV_OFFLINE=1 uv run --locked --no-sync pytest -q)`: **123
  passed**, 5.22 s.
- `(cd web && npm run typecheck && npm run build && npm test)`: typecheck and
  production build **OK** (Vite 500 kB chunk warning only), **54 tests
  passed**.
- `CREATION_BROWSER_TESTS=1 ... pytest tests/e2e/test_browser_smoke.py -q`:
  **4 passed**, 58.01 s — Chromium 1280×900, Firefox 1280×900, Chromium
  480×800, Firefox 480×800.  Playwright was installed into the local venv with
  `uv pip install playwright` (operator tool, not in `uv.lock`); the cached
  Chromium/Firefox builds were used.
- `pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py`:
  **9 passed**, 14.12 s (seven real stdio MCP cases including the new V06
  parity case, and two wheel cases).
- Wheel: built and unpacked into a temporary directory, then run from an empty
  working directory; migration, one mock job (`SUCCEEDED`, artifacts present)
  and the config digest (64 hex) succeeded (`tests/core/test_wheel_packaging.py`).
- `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests
  contracts audit`: **clean**.
- V04/V05/V07 contention cases: three separate reruns (plus three internal
  writer holds in V05) all green, 8.45 s per run.
- V06 concurrent-probe REST + real stdio MCP parity: three separate reruns all
  green.

### Fixtures versus physical measurements and unverified operator gates

Every V01–V07 measurement uses fixtures: a fake dedicated unit, a fake NVML
observer, an `httpx.MockTransport` or a loopback uvicorn fixture, real native
child processes, temporary SQLite and a temporary data root.  The V02 byte
counts and physical walk are configured-ledger and temporary-filesystem
measurements, not physical disk measurements.  The V04 SQLite contention, V05
writer hold and V07 fixed clock are temporary-file measurements, not
power-loss or production-database measurements.

Unverified operator gates (none claimed by this record): A16 real
GPU/NVML/systemd measurements, a real Stable Audio instance and real
credentials, a physical `ENOSPC`/power-loss recovery exercise, GitHub Actions
execution, product MCP clients (OpenCode/Codex/Claude Code) and real SSH/TLS.

### Newly found application defects

None.  The V01–V07 regressions pass on the integrated base, and no new
application defect was found while writing them.  KI-6 (Stable Audio GET
reusing the POST `Content-Length`) remains resolved by `f7d3521`.

### Integration

The package was merged into `main` as `891c56d` (parents `7818819` and
`7d2bae5`).  The merged tree re-ran `contracts/validate.py` (**OK**), the
standard suite (`895 passed, 4 skipped`, 256.92 s, browser opt-in only) and
`ruff --select F821` (**clean**); the MCP, web, browser, stdio and wheel gates
above were run on the identical `fix/v5-qa` tree and are unchanged by the
merge.
