# Re-audit 2f601bc → regression map (S01–S09)

Target audited implementation: `2f601bc`.  Base for this package: `96e2689`
(the G1/G2/G3 merges `eda2ff9`, `1bdd97e`, `efb4312` and the CPU capability
refresh `003f9df`).  Branch: `fix/g4-qa`.

The diagnostic `audit/recheck-2f601bc/verify.py` prints corrected behaviour but
aborts where it asserted the old defect (4 s submit 422, missing sample
`QUEUED`, S05 monkeypatch signature, S03/S04 expected faults).  Its exit status
is **not** acceptance.  The tests below assert the corrected outcomes and live
in `tests/integration/test_recheck2_regressions.py`; the owning suites are
listed for traceability and are part of the full standard run.

All cases drive the real application (`create_app` with its ASGI lifespan), the
real `RuntimeService`, the real `StableAudioAdapter`, the real `ObjectStore` and
the real SQLite database.  Only the external world is faked: a dedicated
systemd unit, NVML, the upstream Stable Audio HTTP service and, for the MCP
case, a loopback uvicorn origin.  No standard test contacts CUDA, systemd, a
model weight, the network or a real service.

## S01–S09

| # | Corrected outcome asserted | Integration regression | Owner-suite evidence |
|---|---|---|---|
| **S01** | Delayed listener → 202, exactly one unit start, authenticated health/models, one load, one generate POST and a valid WAV; persistent refusal → `FAILED/MODEL_UNAVAILABLE`, no load/generate and the owned worker reclaimed; rejected credentials → no load/generate; cancellation during readiness → terminal `CANCELLED` without generate | `test_delayed_listener_starts_once_and_publishes_one_wav`, `test_persistent_refusal_reclaims_the_worker_without_load_or_generate`, `test_rejected_credentials_never_reach_load_or_generate`, `test_cancellation_during_readiness_is_terminal_without_generate` | `tests/backends/test_stable_audio_readiness.py` |
| **S02** | Matching non-loopback endpoint in both config and adapter → degraded, zero unit start/stop/cgroup/is-active, zero HTTP (including `/v1/backends`), audio submit 503 and the CPU app still works | `test_matching_non_loopback_endpoint_never_starts_or_probes` | `tests/core/test_startup_wiring.py::test_a_non_loopback_endpoint_is_rejected_before_any_probe` |
| **S03** | Global `device_uuid` ≠ binding `device_uuid` → start refused, zero unit/HTTP and 503; the Runtime itself refuses the mismatched observer/binding identity with zero unit actions; matching identity starts once and generates | `test_global_and_binding_gpu_mismatch_refuses_start_without_side_effects`, `test_runtime_itself_refuses_a_mismatched_global_and_binding_identity`, `test_matching_global_and_binding_identity_starts_once` | `tests/core/test_startup_wiring.py` (device identity), `tests/runtime/test_binding.py::test_device_identity_mismatch_refuses_start_without_any_unit_action` |
| **S04** | PID 8101 attributed while running, then PID 8102 appears and the pre-stop cgroup read fails → `FAILED/CLEANUP_UNVERIFIED`, GPU `QUARANTINED`, later work stays `QUEUED`; a clean restart recovers and succeeds | `test_pid_turnover_with_a_failed_pre_stop_read_quarantines_and_recovers` | `tests/runtime/test_stop_attribution.py::test_pid_turnover_with_a_failed_pre_stop_read_quarantines` |
| **S05** | The audit's synchronised temp→object rename during a capacity scan saves exactly one object against a 157 B cap, `usage() <= cap`, `reserved_bytes == 0` and no temp file; a normal mixed upload + generation stays within budget and settles exactly | `test_rename_during_the_capacity_scan_cannot_over_commit`, `test_normal_mixed_upload_and_generation_stay_within_the_budget` | `tests/core/test_storage_capacity.py::test_rename_during_the_capacity_scan_cannot_over_commit`, `test_mixed_upload_and_generation_share_the_budget` |
| **S06** | First 1 s job observes upstream max 3 → REST max/default 3/3 immediately, no `/v1/backends` diagnostic probe; 4 s submit 422 with no generate; 3 s at the limit still succeeds; MCP `get_model` returns the same document verbatim | `test_first_load_publishes_the_observed_maximum_without_a_backend_get`; `tests/e2e/test_mcp_stdio.py::test_mcp_get_model_publishes_the_observed_audio_maximum` | `tests/core/test_capability_refresh.py` |
| **S07** | One missing sample after admission → `QUEUED/gpu_offline` with start/load/run 0; recovery → `SUCCEEDED` with one start/load/run; persistent missing → `FAILED/RESOURCE_WAIT_EXPIRED` with zero side effects | `test_one_missing_sample_requeues_then_succeeds`, `test_persistent_missing_sample_expires_the_gpu_wait` | `tests/runtime/test_withdrawal_requeue.py` |
| **S08** | 1 s job with a 5.4 s writer lock → `FAILED/TIMEOUT`, zero assets/files; short contention within the deadline still publishes; a cancel committed before a busy writer stays `CANCELLED` with zero publication | `test_writer_hold_past_the_busy_timeout_is_a_timeout`, `test_cancel_before_a_busy_writer_stays_cancelled`; guard: `test_recheck_regressions.py::test_contended_but_unexpired_claim_still_publishes` | `tests/core/test_deadlines.py::test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout`, `test_cancel_persisted_before_the_deadline_wins_over_a_busy_writer` |
| **S09** | Indexed PNG without `PLTE` → 422; corrupt deflate with valid CRCs → 422 and a generated artifact → `FAILED/ARTIFACT_INVALID`; valid indexed and Adam7 PNGs are accepted | `test_import_rejects_a_missing_palette_and_a_corrupt_deflate`, `test_generated_corrupt_png_is_artifact_invalid`, `test_import_accepts_valid_indexed_and_adam7_pngs` | `tests/core/test_media_validation.py` (S09 cases) |

## Preserved prior regressions

The R01–R10 map in [RECHECK_REGRESSIONS.md](RECHECK_REGRESSIONS.md) and the W6
release gates in [AUDIT_REGRESSIONS.md](AUDIT_REGRESSIONS.md) are unchanged and
still run in the standard command.  No prior assertion was weakened; the only
shared-fixture change adds optional `readiness_seconds`, `service_token`,
`endpoint` and refusal controls to `tests/integration/recheck_support.py` and
does not alter the default R01–R10 paths.

Notable preserved evidence:

- `test_recheck_regressions.py` — all R01–R10 cases, including the R05 1.25 s
  writer-contention case and the R06 concurrent-writer barriers.
- `test_process_lifecycle.py` — real second-process refusal, real SIGKILL
  restart, durable `LOADING` over REST.
- `test_audit_regressions.py` — corrupt object, tombstone retry, shipped
  config, header-only PNG, changed model snapshot.
- `test_openapi_matrix.py` — every operation/status/required header, 503
  `Retry-After`.
- `tests/e2e/test_mcp_stdio.py` — 12 tools, schema/error parity, inline PNG cap.
- `tests/e2e/test_browser_smoke.py` — Chromium and Firefox at 1280×900 and
  480×800 (opt-in).
- `tests/core/test_wheel_packaging.py` — wheel contains runtime assets and runs
  from an empty directory.

## Remaining skips

- `tests/e2e/test_browser_smoke.py` is opt-in (`CREATION_BROWSER_TESTS=1`);
  Playwright is operator-installed and not in `uv.lock`.  It is executed
  separately for the release gate.
- A16 (real GPU/NVML/systemd), a real Stable Audio instance and A14
  product-specific MCP clients remain operator activities; no standard test
  contacts them.
- `tests/e2e/test_mcp_stdio.py` skips cleanly only if `mcp/pyproject.toml` is
  absent; in this repository it is present and the suite runs.
