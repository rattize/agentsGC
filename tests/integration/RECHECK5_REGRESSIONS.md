# Re-audit 210ad7f → regression map (V01–V07)

Target audited implementation: `210ad7f` (audit HEAD `82184b0`).  Base for this
package: the remediation merges `fef7734` (worker V02/V03), `f0d8332`
(backends V06) and `c0f13ba` (core V01/V04/V05/V07), plus the QA expectation
correction `7818819` (framed U02 boundary).  Branch: `fix/v5-qa`.

The diagnostic `audit/recheck-210ad7f/reproduce.py` asserts the *old* defects;
its exit status is **not** acceptance.  The corrected outcomes are asserted by
`tests/integration/test_recheck5_regressions.py` (11 cases), the V06 real-stdio
MCP parity case in `tests/e2e/test_mcp_stdio.py`, and the preserved
owner-suite regressions below.  Every case drives the real application
(`create_app` with its ASGI lifespan), the real `RuntimeService`, the real
adapters, the real `ObjectStore`, real native child processes and the real
SQLite database.  Only the external world is faked: a dedicated systemd unit,
NVML, the upstream Stable Audio HTTP service and, for V05, a loopback uvicorn
listener.  No standard test contacts CUDA, systemd, a model weight or an
external network service.

## V01–V07

| # | Corrected outcome asserted | Integration regression | Owner-suite evidence |
|---|---|---|---|
| **V01** | A real `POST /v1/assets` import is held at the object-directory barrier and the HTTP request is cancelled.  The cancelled worker thread stays tracked; shutdown does not release the data root, and a second `Container` gets `StoreLocked` while the import is held.  After release the import finishes before the hand-off; the next owner acquires only then, and no object directory or row appears after it owns the root. | `test_recheck5_regressions.py::test_cancelled_import_is_held_until_shutdown_releases_the_store`; preserved `test_recheck4_regressions.py::test_final_commit_guard_keeps_the_store_until_the_writer_ends`, `test_collection_past_a_short_shutdown_grace_keeps_the_store`; `test_recheck3_regressions.py::test_publication_blocked_at_shutdown_cannot_commit_after_handoff`, `test_shutdown_holds_the_store_while_collection_io_is_in_flight`, `test_preparation_blocked_at_shutdown_leaves_no_durable_change`; `test_process_lifecycle.py::test_graceful_shutdown_hands_off_without_a_stale_writer`, `test_sigkill_restart_interrupts_running_resumes_queued_and_preserves_succeeded`, `test_second_real_process_on_the_same_root_refuses_and_preserves_state` | `tests/core/test_store_ownership.py`, `tests/core/test_storelock.py`, `studio/core/storeio.py` `StoreIO`, `studio/api/assets.py` `import_asset`, `Dispatcher.close` |
| **V02** | Cap 64 B: a native child that sends two 48 B framed artifacts through `spawn_worker` → `FAILED/DISK_FULL`, zero assets/fragments; the independent filesystem walk and the ledger never exceed 64 B.  A valid 79 B framed artifact plus its 79 B placement fits exactly in 158 B.  Native output, an upload, a private input copy and placement share one budget under concurrent load.  A direct-write child is denied before a byte exists.  Cancel/restart reclaim the quota. | `test_native_two_frames_never_exceed_the_cap_on_disk_or_ledger`, `test_native_79_byte_artifact_and_placement_fit_158`, `test_native_output_upload_and_placement_share_one_budget`, `test_native_child_direct_write_is_denied_before_writing`; preserved `test_recheck4_regressions.py::test_native_worker_over_budget_fails_disk_full_with_zero_fragments`, `test_native_worker_exact_fit_settles_and_publishes`; `test_recheck3_regressions.py::test_audit_budget_rejects_the_mock_output_with_zero_fragments`, `test_exact_fit_mock_generation_succeeds_and_settles`, `test_concurrent_upload_and_generation_with_private_inputs_stay_in_budget`, `test_failure_cancel_and_restart_reclaim_the_staging_budget` | `tests/backends/test_native_worker_budget.py::test_native_child_two_frames_over_aggregate_budget_fails_disk_full`, `test_native_worker_real_app_exact_fit_publishes`, `test_native_child_direct_write_is_denied_before_writing`, `test_native_worker_valid_artifact_and_placement_fit_exactly`, `test_native_output_upload_inputs_and_placement_share_the_budget`, `test_cancelled_and_restarted_native_worker_releases_its_quota`; `studio/backends/paths.py` `spawn_worker`, `studio/storage/staging.py`, `studio/storage/objects.py` `_NativeProcess` |
| **V03** | A leader forks a descendant and exits 0; `wait()` does not return until the descendant is reaped, the reservation is 0 B and staging is removed.  Releasing the descendant cannot recreate staging.  Core cleanup/cancel/shutdown reaps the group before removing the tree; an unrelated process group is never signalled. | `test_wait_reaps_descendant_before_releasing_the_fence`, `test_cleanup_reaps_descendant_before_releasing_the_fence`; preserved T01 collection/shutdown cases and the real-process hand-off | `tests/backends/test_native_worker_budget.py::test_wait_reaps_descendant_before_releasing_the_fence`, `test_cancel_reaps_descendant_before_releasing_the_fence`, `test_cleanup_staging_reaps_descendant_before_releasing_the_fence`, `test_cleanup_all_staging_reaps_descendant_before_releasing_the_fence`; `studio/storage/objects.py` `_reap_group`, `_stop_native`, `cleanup_staging` |
| **V04** | A real SQLite `BEGIN IMMEDIATE` makes the first GPU recovery slot release return `SQLITE_BUSY`.  The slot and the quarantine flag stay held; after release three ticks free the slot and the next GPU job is admitted and succeeds.  No quarantine flag is cleared before the durable release. | `test_gpu_recovery_retries_after_sqlite_busy` | `tests/core/test_store_ownership.py`, `tests/core/test_dispatch.py` (GPU recovery/claim), `studio/core/dispatch.py` `_refresh_gpu_gate`, `studio/core/jobs.py` `release_slot` |
| **V05** | With a real SQLite writer held ~400 ms, the real deadline path's `begin_timeout` waits off the event loop; a loopback `GET /v1/jobs/{id}` answers in <0.15 s while the writer is held.  After release the job settles `FAILED/TIMEOUT` with zero assets and zero object files.  A cancel persisted before the deadline wins (`CANCELLED`). | `test_timeout_write_keeps_a_loopback_get_responsive`; preserved `test_recheck4_regressions.py::test_tick_and_loop_stay_responsive_during_sqlite_writer_contention`; `test_recheck2_regressions.py::test_writer_hold_past_the_busy_timeout_is_a_timeout`, `test_cancel_before_a_busy_writer_stays_cancelled`; `tests/core/test_deadlines.py::test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout` | `studio/core/dispatch.py` `_expire`, `studio/core/jobs.py` `begin_timeout`, `studio/core/storeio.py` |
| **V06** | Hold `/models/load`; a concurrent degraded diagnostic observes health 20 s and catalogue 503.  After release the published bound is 3 s, `adapter.qualified` is true, and `last_health["max_duration"] == 20` with `qualified is False`.  REST and the real stdio MCP `get_model` agree; reading the capability adds no probe and no unit start. | `test_successful_load_does_not_qualify_a_concurrent_degraded_probe`; `tests/e2e/test_mcp_stdio.py::test_mcp_parity_while_a_successful_load_and_a_degraded_probe_overlap`; preserved `test_mcp_stdio.py::test_mcp_keeps_the_qualified_bound_when_a_reprobe_is_degraded`, `test_mcp_reports_the_configured_bound_after_a_failed_load`; `test_recheck3_regressions.py::test_failed_generation_after_a_qualified_load_keeps_the_observed_maximum`, `test_failed_load_keeps_the_configured_maximum` | `tests/backends/test_stable_audio_recheck4.py`, `tests/core/test_capability_refresh.py`, `studio/backends/stable_audio/__init__.py` `load`/`_publish_observed` |
| **V07** | Fixed clock and real SQLite: after the first sample the clock is advanced 2 s while a competing writer holds the transaction.  The clock is sampled only after the writer lock is acquired; after release two ordinary updates persist exactly one row/revision +1.  `LOADING`/`RUNNING` transitions remain immediate and a terminal failure leaves no marker. | `test_progress_after_writer_wait_is_one_write`; preserved `test_recheck4_regressions.py::test_marker_expiry_is_serialised_with_a_fresh_update`; `test_recheck3_regressions.py::test_stage_changes_in_one_fixed_tick_are_rate_limited`, `test_loading_and_running_are_immediate_and_stale_fences_are_rejected`, `test_success_failure_and_cancel_leave_no_progress_marker` | `tests/core/test_progress.py`, `tests/core/test_progress_lifecycle.py`, `studio/core/jobs.py` `record_progress` |

## Preserved prior regressions

The R01–R10 map ([RECHECK_REGRESSIONS.md](RECHECK_REGRESSIONS.md)), the
S01–S09 map ([RECHECK2_REGRESSIONS.md](RECHECK2_REGRESSIONS.md)), the T01–T06
map ([RECHECK3_REGRESSIONS.md](RECHECK3_REGRESSIONS.md)), the U01–U06 map
([RECHECK4_REGRESSIONS.md](RECHECK4_REGRESSIONS.md)) and the W6 gates
([AUDIT_REGRESSIONS.md](AUDIT_REGRESSIONS.md)) are unchanged and still run in
the standard command.

Notable preserved evidence:

- `test_recheck_regressions.py` — all R01–R10 cases.
- `test_recheck2_regressions.py` — all S01–S09 cases.
- `test_recheck3_regressions.py` — all T01–T06 cases.
- `test_recheck4_regressions.py` — all U01–U06 cases, including the framed U02
  native boundary.
- `test_process_lifecycle.py` — real second-process refusal, real SIGKILL
  restart, durable `LOADING` and the real-process graceful hand-off.
- `test_audit_regressions.py` — corrupt object, tombstone retry, shipped config,
  header-only PNG, changed model snapshot.
- `test_openapi_matrix.py` — every operation/status/required header, 503
  `Retry-After`.
- `tests/e2e/test_mcp_stdio.py` — 12 tools, schema/error parity, inline PNG cap,
  observed audio maximum and the V06 concurrent-probe parity.
- `tests/e2e/test_browser_smoke.py` — Chromium and Firefox at 1280×900 and
  480×800 (opt-in).
- `tests/core/test_wheel_packaging.py` — wheel contains runtime assets and runs
  from an empty directory.

## Fixture seams

Only test-owned files changed:

- `tests/integration/test_recheck5_regressions.py` adds the V01–V07 cases, a
  loopback uvicorn helper for V05, an async GPU app helper for V04, a combined
  ledger/physical capacity sampler and native child/descendant fixtures.
- `tests/e2e/test_mcp_stdio.py` adds the V06 real stdio MCP parity case.
- No application, contract, audit, web, MCP, config or migration file changed.

## Remaining skips and operator gates

- `tests/e2e/test_browser_smoke.py` is opt-in (`CREATION_BROWSER_TESTS=1`);
  Playwright is operator-installed and not in `uv.lock`.  It is executed
  separately for the release gate.
- A16 real GPU/NVML/systemd measurements, a real Stable Audio instance and real
  credentials, a physical `ENOSPC`/power-loss recovery exercise, GitHub Actions
  execution, product-specific MCP clients (OpenCode/Codex/Claude Code) and real
  SSH/TLS remain operator gates; no standard test contacts them.
- The V02 byte counts, the V04 SQLite contention and the V05/V07 writer holds
  are fixture measurements of the configured ledger, a temporary SQLite file
  and a temporary filesystem.  They are not physical disk, GPU or power-loss
  measurements.
