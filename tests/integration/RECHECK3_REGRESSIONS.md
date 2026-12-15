# Re-audit 0d9a9ea → regression map (T01–T06)

Target audited implementation: `0d9a9ea`.  Base for this package: the W1–W4
merges (`db86c13`, `63199fb`, `421e5c2`, `4d42bfb`) on `fix/r3-qa`.  Branch:
`fix/r3-qa`.

The diagnostic `audit/recheck-0d9a9ea/verify.py` aborts where it asserts the old
defect (T01 `KeyError: 'assets'`, T02 `KeyError: 'usage'`, T03 slow path
`KeyError: 'load'`); its exit status is **not** acceptance.  The corrected
outcomes are asserted by `tests/integration/test_recheck3_regressions.py`
(21 cases), `tests/integration/test_process_lifecycle.py` (one real
second-process case) and `tests/e2e/test_mcp_stdio.py` (one stdio MCP case).
The owning suites (`tests/core`, `tests/runtime`, `tests/backends`) added the
unit-level regressions during W1–W4; they are listed for traceability and are
part of the full standard run.

All cases drive the real application (`create_app` with its ASGI lifespan), the
real `RuntimeService`, the real `StableAudioAdapter`/mock adapters, the real
`ObjectStore` and the real SQLite database.  Only the external world is faked:
a dedicated systemd unit, NVML and the upstream Stable Audio HTTP service.  No
standard test contacts CUDA, systemd, a model weight, the network or a real
service.

## T01–T06

| # | Corrected outcome asserted | Integration regression | Owner-suite evidence |
|---|---|---|---|
| **T01** | A held success CAS loses to the next owner: the old writer raises `StoreOwnershipLost`, SQLite rows and store files are byte-for-byte unchanged after the next real owner acquires the lock. A held collection keeps the store lock (a contender gets `StoreLocked`) and its staging tree is not deleted underneath the copy; after shutdown the next owner recovers `INTERRUPTED` and reclaims/quarantines the placed copies. A held claim/input preparation also keeps the lock, leaves no staging and recovers `INTERRUPTED`. A real second process starts after a graceful first-process shutdown while the publication thread is still blocked, and the stale writer changes nothing after hand-off. | `test_recheck3_regressions.py::test_publication_blocked_at_shutdown_cannot_commit_after_handoff`, `test_shutdown_holds_the_store_while_collection_io_is_in_flight`, `test_preparation_blocked_at_shutdown_leaves_no_durable_change`; `test_process_lifecycle.py::test_graceful_shutdown_hands_off_without_a_stale_writer` | `tests/core/test_store_ownership.py` (ownership, publication/collection/preparation barriers), `tests/core/test_storelock.py` |
| **T02** | cap 100 B, reserve 1 B → `FAILED/DISK_FULL`, zero assets, zero staging/object fragments, sampled `usage()+reserved_bytes <= 100`. The exact fit (510 B) succeeds and settles at 255 B. A concurrent upload + generation + private input copy share one ledger and stay within 760 B with no temp/staging residue. Failure, cancel and restart each return the reservation; startup removes a crash staging tree and a later job succeeds. | `test_recheck3_regressions.py::test_audit_budget_rejects_the_mock_output_with_zero_fragments`, `test_exact_fit_mock_generation_succeeds_and_settles`, `test_concurrent_upload_and_generation_with_private_inputs_stay_in_budget`, `test_failure_cancel_and_restart_reclaim_the_staging_budget` | `tests/core/test_storage_capacity.py` (audit case, exact fit, fixture over-budget, failure/cancel/restart, concurrent writers), `studio/storage/staging.py` gates |
| **T03** | A `/health` or `/models` response crossing a 50 ms readiness window → no load and no generate, `FAILED/MODEL_UNAVAILABLE`; a slow health skips the catalogue. `/health` 401/403 followed by a catalogue disconnect → exactly one `/health`, zero `/models`, no load/generate. A read timeout is not retried. Cancellation during a slow health response is terminal without load/generate. A success inside the window → one health, one catalogue, one load, one generate and a valid RIFF/WAVE. | `test_recheck3_regressions.py::test_slow_health_crossing_the_window_never_loads_or_generates`, `test_slow_models_crossing_the_window_never_loads_or_generates`, `test_auth_denial_then_catalogue_disconnect_is_one_health[401\|403]`, `test_read_timeout_during_readiness_is_not_retried`, `test_cancellation_during_a_slow_health_response_is_terminal`, `test_success_inside_the_window_loads_and_generates_once` | `tests/backends/test_stable_audio_readiness.py` (slow health/models, 401+catalogue disconnect, read timeout, cancellation, zero window) |
| **T04** | Qualified load then generate 500 → REST and the real stdio MCP `get_model` both advertise `maximum=3`, `default=3`; a 4 s submit is 422 `INVALID_INPUT` on REST and the same code over MCP; reading the capability adds no upstream request; no extra load/start. A failed load keeps `maximum=30`, `qualified=false`, no generate, and a 4 s submit is still accepted. | `test_recheck3_regressions.py::test_failed_generation_after_a_qualified_load_keeps_the_observed_maximum`, `test_failed_load_keeps_the_configured_maximum`; `tests/e2e/test_mcp_stdio.py::test_mcp_reports_the_qualified_maximum_after_a_failed_generation` | `tests/core/test_capability_refresh.py::test_a_failed_generate_still_publishes_the_observed_maximum` |
| **T05** | With a GPU stop held: two CPU jobs start and finish, a third CPU job cancels and settles `CANCELLED`; the GPU job stays `CANCELLING`, the next GPU job stays `QUEUED`, the unit is not restarted (`start_calls == 1`). After the stop is confirmed the GPU job is `CANCELLED` and the next GPU job succeeds with exactly one more start. Repeating with a stop that raises `UnitError` → `FAILED/CLEANUP_UNVERIFIED`, GPU `QUARANTINED`, the next GPU job stays queued, and the CPU lane still serves. | `test_recheck3_regressions.py::test_two_cpu_jobs_and_a_cpu_cancel_settle_while_a_gpu_stop_is_held`, `test_a_quarantining_gpu_stop_does_not_block_the_cpu_lane` | `tests/core/test_dispatch_lanes.py`, `tests/runtime/test_lane_independence.py` |
| **T06** | Fixed clock, four stage changes in one tick → exactly one normal progress write and `revision + 1`; the next tick admits exactly one more. `LOADING`/`RUNNING` transitions are immediate even in one tick. A requeue clears the fence history and the old fence is rejected without a marker; a new fence's own transition is immediate and a same-tick normal write is still limited. Success, failure and cancel leave no marker. | `test_recheck3_regressions.py::test_stage_changes_in_one_fixed_tick_are_rate_limited`, `test_loading_and_running_are_immediate_and_stale_fences_are_rejected`, `test_success_failure_and_cancel_leave_no_progress_marker` | `tests/core/test_progress.py`, `tests/core/test_progress_lifecycle.py` |

## Preserved prior regressions

The R01–R10 map ([RECHECK_REGRESSIONS.md](RECHECK_REGRESSIONS.md)), the S01–S09
map ([RECHECK2_REGRESSIONS.md](RECHECK2_REGRESSIONS.md)) and the W6 gates
([AUDIT_REGRESSIONS.md](AUDIT_REGRESSIONS.md)) are unchanged and still run in
the standard command.  No prior assertion was weakened.

Notable preserved evidence:

- `test_recheck_regressions.py` — all R01–R10 cases.
- `test_recheck2_regressions.py` — all S01–S09 cases, including the R01–R10
  guards it reuses.
- `test_process_lifecycle.py` — the real second-process refusal, the real
  SIGKILL restart, durable `LOADING` over REST and the new graceful hand-off.
- `test_audit_regressions.py` — corrupt object, tombstone retry, shipped config,
  header-only PNG, changed model snapshot.
- `test_openapi_matrix.py` — every operation/status/required header, 503
  `Retry-After`.
- `tests/e2e/test_mcp_stdio.py` — 12 tools, schema/error parity, inline PNG cap,
  observed audio maximum.
- `tests/e2e/test_browser_smoke.py` — Chromium and Firefox at 1280×900 and
  480×800 (opt-in).
- `tests/core/test_wheel_packaging.py` — wheel contains runtime assets and runs
  from an empty directory.

## Fixture seams added

Only test-owned files changed:

- `tests/integration/_server_helper.py` gained `CREATION_TEST_PUBLISH_BARRIER`
  (hold the real success CAS in the child process) and
  `CREATION_TEST_SHUTDOWN_FILE` (run uvicorn's graceful lifespan shutdown; the
  helper runs uvicorn on a worker thread so the parent can read the ready line,
  which means uvicorn's own SIGTERM handler is not installed in that thread).
- `tests/integration/recheck_support.py` gained `AudioUpstream.fail_generate` /
  `fail_load` flags and an optional `models=` argument for `gpu_stack`.  The
  default R01–R10 and S01–S09 paths are unchanged.

## Remaining skips and operator gates

- `tests/e2e/test_browser_smoke.py` is opt-in (`CREATION_BROWSER_TESTS=1`);
  Playwright is operator-installed and not in `uv.lock`.  It is executed
  separately for the release gate.
- A16 (real GPU/NVML/systemd), a real Stable Audio instance, GitHub Actions
  execution, product-specific MCP clients (OpenCode/Codex/Claude Code) and real
  SSH/TLS remain operator gates; no standard test contacts them.
- T05 uses a fake unit whose `stop` blocks or raises; the real systemd stop,
  cgroup and NVML measurements remain A16.
- T02 measures the configured ledger and the filesystem on a temporary data
  root; a physical `ENOSPC` injection and real-user-data recovery remain
  operator recovery exercises.
