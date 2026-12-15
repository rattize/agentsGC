# Re-audit 2bac20c → regression map (U01–U06)

Target audited implementation: `2bac20c` (audit HEAD `e5e0b10`).  Base for this
package: the three remediation merges `5a4d2ce` (worker), `3a7249e`
(backends) and `36023fd` (core), plus the QA expectation corrections
`accf0dc`/`81ad9fa`.  Branch: `fix/r4-qa`; package commit `ff08723`, with the
Stable Audio exact-fit follow-up `7101400`.
The diagnostic `audit/recheck-2bac20c/reproduce.py` asserts the *old* defects
on `2bac20c`; its exit status is **not** acceptance.  The corrected outcomes
are asserted by `tests/integration/test_recheck4_regressions.py` (10 cases plus
one strict `xfail` blocked by a newly found Backends defect),
`tests/e2e/test_mcp_stdio.py` (two real stdio MCP cases) and the preserved
owner-suite regressions.  All cases drive the real application
(`create_app` with its ASGI lifespan), the real `RuntimeService`, the real
`StableAudioAdapter`/mock adapters, the real `ObjectStore` and the real SQLite
database.  Only the external world is faked: a dedicated systemd unit, NVML,
the upstream Stable Audio service (a loopback HTTP server for U03/U04) and the
real stdio MCP subprocess.  No standard test contacts CUDA, systemd, a model
weight or an external network service.

## U01–U06

| # | Corrected outcome asserted | Integration regression | Owner-suite evidence |
|---|---|---|---|
| **U01** | The real final SQL `COMMIT` is held after the last ownership check; shutdown keeps the data root and a second `Container` gets `StoreLocked`. After release the writer commits before the hand-off, and the next owner sees exactly the committed rows/files with no post-hand-off write. A collection held past a 0.1 s shutdown grace keeps the lock; the staging tree is removed only after the copy ends, and the next owner recovers `INTERRUPTED`, reclaims the placed copies and does not touch the old staging. Real SIGKILL, second-process refusal and the real-process graceful hand-off stay green. | `test_final_commit_guard_keeps_the_store_until_the_writer_ends`, `test_collection_past_a_short_shutdown_grace_keeps_the_store`; preserved `test_recheck3_regressions.py::test_publication_blocked_at_shutdown_cannot_commit_after_handoff`, `test_shutdown_holds_the_store_while_collection_io_is_in_flight`, `test_preparation_blocked_at_shutdown_leaves_no_durable_change`; `test_process_lifecycle.py::test_graceful_shutdown_hands_off_without_a_stale_writer`, `test_sigkill_restart_interrupts_running_resumes_queued_and_preserves_succeeded`, `test_second_real_process_on_the_same_root_refuses_and_preserves_state` | `tests/core/test_store_ownership.py`, `tests/core/test_storelock.py`, `studio/core/db.py` `commit_guard`, `Container.release_store`, `Dispatcher._io` |
| **U02** | A native child started through `spawn_worker` with cap 64 B / reserve 1 B writing 101 B → `FAILED/DISK_FULL`, zero assets, zero staging/object fragments, sampled `usage()+reserved_bytes <= 64`. A valid 79 B child output plus its 79 B placement fits exactly in 158 B and publishes. A normal Stable Audio WAV plus its placement copy fits exactly in `2 x 4044 B`. The raw `asyncio.create_subprocess_exec` bypass is a documented residual: the child is not stopped mid-write, but its 101 B are charged by `usage()` and rejected at collection with `DISK_FULL`, zero assets/fragments. Normal mock exact-fit/concurrent/cancel/restart and Stable Audio normal paths stay green. | `test_native_worker_over_budget_fails_disk_full_with_zero_fragments`, `test_raw_subprocess_bypass_is_charged_and_rejected_at_collection`, `test_native_worker_exact_fit_settles_and_publishes`, `test_stable_audio_exact_fit_settles_inside_the_budget`; preserved `test_recheck3_regressions.py::test_audit_budget_rejects_the_mock_output_with_zero_fragments`, `test_exact_fit_mock_generation_succeeds_and_settles`, `test_concurrent_upload_and_generation_with_private_inputs_stay_in_budget`, `test_failure_cancel_and_restart_reclaim_the_staging_budget`, `test_recheck3_regressions.py::test_success_inside_the_window_loads_and_generates_once` | `tests/backends/test_native_worker_budget.py`, `tests/core/test_storage_capacity.py`, `studio/backends/paths.py`, `studio/storage/staging.py` |
| **U03** | A real loopback server sends headers immediately and tricks the body every ~35 ms: with a 120 ms window the readiness exchange ends near 120 ms (not ~290 ms), only `/health` is issued, no `/models`, no load and no generate, and the job is `FAILED/MODEL_UNAVAILABLE`. With a 35 ms window and a real closed loopback port, exactly one `/health` is issued. A success just inside the window still performs one load and one generate with a valid RIFF/WAVE. | `test_real_loopback_slow_body_ends_readiness_near_the_window`, `test_real_loopback_persistent_refusal_sends_one_health`; `test_real_loopback_success_inside_the_window_loads_and_generates_once` is a strict `xfail` for the Backends header defect below; preserved `test_recheck3_regressions.py::test_slow_health_crossing_the_window_never_loads_or_generates`, `test_slow_models_crossing_the_window_never_loads_or_generates`, `test_auth_denial_then_catalogue_disconnect_is_one_health`, `test_read_timeout_during_readiness_is_not_retried`, `test_cancellation_during_a_slow_health_response_is_terminal` | `tests/backends/test_stable_audio_recheck4.py`, `tests/backends/test_stable_audio_readiness.py`, `studio/backends/stable_audio/__init__.py` `_get`/`_probe_until_ready` |
| **U04** | Qualify 3 s, then `/v1/backends` sees health 20 s + catalogue 503: REST and the real stdio MCP `get_model` still advertise 3/3; a 4 s submit is never accepted (422 while the 3 s bound is healthy, 503 `MODEL_UNAVAILABLE` while the backend is degraded); reading the capability adds no probe and no unit start. A fully ok re-probe with 20 s publishes 20/10 over both surfaces, after which 4 s is accepted. A failed load keeps 30/10, `qualified=false`, no generate, and still accepts 4 s. | `tests/e2e/test_mcp_stdio.py::test_mcp_keeps_the_qualified_bound_when_a_reprobe_is_degraded`, `test_mcp_reports_the_configured_bound_after_a_failed_load`; preserved `test_recheck3_regressions.py::test_failed_generation_after_a_qualified_load_keeps_the_observed_maximum`, `test_failed_load_keeps_the_configured_maximum`, `tests/e2e/test_mcp_stdio.py::test_mcp_reports_the_qualified_maximum_after_a_failed_generation` | `tests/backends/test_stable_audio_recheck4.py`, `tests/core/test_capability_refresh.py`, `studio/backends/stable_audio/__init__.py` `_publish_observed` |
| **U05** | Two CPU fences and a fixed clock: B pauses while expiring A's stale marker; A's fresh normal update cannot write during the expiry, then is accepted exactly once, the second same-tick update is refused and `revision` increases by exactly 1. Genuine `PREPARING→LOADING→RUNNING` transitions are immediate in one tick. Failure and requeue leave no marker. | `test_marker_expiry_is_serialised_with_a_fresh_update`; preserved `test_recheck3_regressions.py::test_stage_changes_in_one_fixed_tick_are_rate_limited`, `test_loading_and_running_are_immediate_and_stale_fences_are_rejected`, `test_success_failure_and_cancel_leave_no_progress_marker` | `tests/core/test_progress.py`, `tests/core/test_progress_lifecycle.py`, `studio/core/jobs.py` `_progress_lock` |
| **U06** | With a real SQLite `BEGIN IMMEDIATE` held ~400 ms, a 20 ms event-loop callback runs in <0.15 s while a real Dispatcher tick waits off-loop and completes after release; three holds consume the 1 s claim deadline, so the paused publication then settles `FAILED/TIMEOUT` with zero assets and zero object files. The contention/deadline case is repeated three times. | `test_tick_and_loop_stay_responsive_during_sqlite_writer_contention`; preserved `test_recheck2_regressions.py::test_writer_hold_past_the_busy_timeout_is_a_timeout`, `test_cancel_before_a_busy_writer_stays_cancelled`, `tests/core/test_deadlines.py::test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout` | `tests/core/test_deadlines.py`, `studio/core/dispatch.py` `_expire_wait_deadlines`/`_schedule_lane` |

## Newly found application defect (Backends owner)

`studio/backends/stable_audio/__init__.py::_execute` passes the POST request
headers — including `Content-Length` — to `_poll`, `_cancel_upstream`,
`_metadata` and `_download`.  A GET with a non-zero `Content-Length` and no body
is rejected by `h11` before it leaves the client:

```text
h11._util.LocalProtocolError: Too little data for declared Content-Length
```

Reproduction: start the real app with the Stable Audio adapter, replace its
client with a real `httpx.AsyncClient` pointed at a loopback server, then run
`adapter.load(plan)` and `adapter.run(plan, emit)`.  `/health`, `/models`,
`/models/load` and `/audio/generate` succeed; the first `GET /jobs/{id}` raises
the error and the job settles `FAILED/WORKER_CRASH`.  The audit's MockTransport
success case never exercises real HTTP framing.  Owner: Backends
(`studio/backends/stable_audio`).  The U03 success regression is a strict
`xfail` until the header scope is fixed; it will XPASS (and fail the strict
marker) once the defect is corrected.

## Preserved prior regressions

The R01–R10 map ([RECHECK_REGRESSIONS.md](RECHECK_REGRESSIONS.md)), the
S01–S09 map ([RECHECK2_REGRESSIONS.md](RECHECK2_REGRESSIONS.md)), the T01–T06
map ([RECHECK3_REGRESSIONS.md](RECHECK3_REGRESSIONS.md)) and the W6 gates
([AUDIT_REGRESSIONS.md](AUDIT_REGRESSIONS.md)) are unchanged and still run in
the standard command.  The four superseded integration expectations from the
base are preserved: publication hand-off waits for the tracked writer
(`StoreLocked` until it finishes), real-process graceful hand-off expects
`SUCCEEDED` before the second owner, and slow health/models count GETs at the
listener.

Notable preserved evidence:

- `test_recheck_regressions.py` — all R01–R10 cases.
- `test_recheck2_regressions.py` — all S01–S09 cases.
- `test_recheck3_regressions.py` — all T01–T06 cases.
- `test_process_lifecycle.py` — real second-process refusal, real SIGKILL
  restart, durable `LOADING` and the real-process graceful hand-off.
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

## Fixture seams

Only test-owned files changed:

- `tests/integration/test_recheck4_regressions.py` adds the U01–U06 cases, a
  real loopback Stable Audio fixture (`_loopback_upstream`), an async
  app/lifespan helper (`_audio_app`) and the commit/collection barriers.
- `tests/e2e/test_mcp_stdio.py` adds the two U04 real stdio MCP cases and small
  REST helpers.
- No application, contract, audit, web, MCP, config or migration file changed.

## Remaining skips and operator gates

- `test_real_loopback_success_inside_the_window_loads_and_generates_once` is a
  strict `xfail` for the Backends header defect above, not a skipped assertion.
- `tests/e2e/test_browser_smoke.py` is opt-in (`CREATION_BROWSER_TESTS=1`);
  Playwright is operator-installed and not in `uv.lock`.  It is executed
  separately for the release gate.
- A16 real GPU/NVML/systemd measurements, a real Stable Audio instance and real
  credentials, a physical `ENOSPC`/power-loss recovery exercise, GitHub Actions
  execution, product-specific MCP clients (OpenCode/Codex/Claude Code) and real
  SSH/TLS remain operator gates; no standard test contacts them.
- The U02 byte counts and the U06 writer hold are fixture measurements of the
  configured ledger and a temporary SQLite file; they are not physical
  filesystem or power-loss measurements.
