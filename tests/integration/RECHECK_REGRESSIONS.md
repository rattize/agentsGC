# Re-audit failure → regression map (F5)

Every observation in `audit/recheck-58e1d50/FINDINGS.md` (target `58e1d50`)
is mapped to at least one regression that fails on the audited implementation
and passes on the integrated remediation (F1–F4 + the Core requeue + F3).

The cross-cutting regressions live in `tests/integration/` and drive the real
application: `create_app` with its ASGI lifespan, the real `RuntimeService`,
the real `StableAudioAdapter`, the real `ObjectStore` and the real SQLite
database.  Only the external world is faked (a dedicated systemd unit, NVML and
the upstream Stable Audio HTTP service).  The owning suites (`tests/core`,
`tests/runtime`, `tests/backends`) added the unit-level regressions during
F1–F4; they are listed so the map has no gaps.  No test duplicates a Core unit
test: the integration cases assert the HTTP/REST/job-level outcome.

"Fails on 58e1d50" was verified by extracting `58e1d50` into a temporary tree,
copying only `tests/integration/{recheck_support,test_recheck_regressions,
test_openapi_matrix}.py` and running them there: **21 failed, 7 passed**.  The
seven passing cases are the *guards* in the table below: behaviour that was
already correct and must not regress when the finding is fixed.

## R01–R10

| # | Recheck observation | Integration regression | Owner-suite regression | Fails on 58e1d50 because |
|---|---|---|---|---|
| **R01** | A stopped managed unit (valid cold state) → submit 503, 0 starts; recovery never refreshes the catalogue; observed max 3 s vs public 30 s | `test_recheck_regressions.py::test_managed_cold_start_reaches_one_unit_start_and_publishes_a_wav`, `test_idle_then_second_job_cold_starts_again`, `test_rest_and_adapter_publish_the_same_observed_duration_bound`; guard: `test_missing_credentials_are_503_with_zero_unit_starts` | `tests/core/test_managed_cold_start.py` (9 cases), `tests/backends/test_stable_audio_cold_start.py`, `tests/core/test_startup_wiring.py` | Submit returned 503 for the intended cold state and the unit was never started; the catalogue stayed `unhealthy` after recovery and advertised `maximum: 30` with `default: 10`. |
| **R02** | A unit/UUID/endpoint mismatch still reached `Runtime.start` and issued a stop | `test_binding_mismatch_never_touches_the_unit_or_upstream[unit\|device-uuid\|endpoint]` | `tests/core/test_binding_validation.py` | The audited Core degraded the runtime but started it anyway: one stop was issued to a unit it could not attribute. The integration case also proves the CPU control plane and a mock CPU job still work. |
| **R03** | A condition collapsed between `admit` and `execute` and the worker still started | `test_execution_withdraws_a_collapsed_admission_without_starting[memory\|thermal\|external\|missing-sample]`, `test_core_requeues_a_withdrawn_admission_without_publishing` | `tests/runtime/test_execution_admission.py` (10 cases), `tests/core/test_execution_withdrawal.py` | `execute` reused only the old sample, so free VRAM / temperature / external compute changed after `admit` were ignored and the unit started once. The app-level case also pins the Core requeue: the job waits on `gpu_memory` with zero adapter calls. |
| **R04** | Unknown pre-stop cgroup plus a surviving compute context returned a successful stop | `test_unknown_pre_stop_attribution_quarantines_instead_of_succeeding` | `tests/runtime/test_stop_attribution.py` (10 cases) | The audited `finish(keep_warm=False)` returned success and reported `BLOCKED_EXTERNAL`; the job succeeded. Now the job is `FAILED/CLEANUP_UNVERIFIED`, the GPU is `QUARANTINED`, a later job cannot start a worker, and a clean restart recovers. |
| **R05** | A 1 s job published `SUCCEEDED` after a 1.25 s SQLite writer-lock wait | `test_expired_claim_cannot_publish_after_writer_contention`; guard: `test_contended_but_unexpired_claim_still_publishes` | `tests/core/test_deadlines.py` (real writer contention) | The deadline was checked only before publication; `BEGIN IMMEDIATE` waited past it and the success CAS still committed with one asset. Now `FAILED/TIMEOUT`, zero asset rows and zero object files. |
| **R06** | Two writers that both passed the same quota check stored 158 B against a 157 B budget | `test_concurrent_store_writers_cannot_exceed_the_budget`, `test_concurrent_http_uploads_never_exceed_the_budget`, `test_restart_reclaims_incoming_and_staging_bytes`; guard: `test_import_over_the_budget_is_503_and_keeps_existing_bytes` | `tests/core/test_storage_capacity.py` (10 cases) | Usage and write were separate; the barrier case deterministically over-commits, `usage()` did not count incoming/staging bytes, and a restart left them behind. |
| **R07** | A valid preview-only adapter result was published as `SUCCEEDED` with `artifact_ids=[]` | `test_preview_only_result_fails_without_publishing`; guard: `test_mixed_source_and_preview_result_is_a_valid_job` | `tests/core/test_publication.py` | Only the artifact count was checked, not the role. Now `FAILED/ARTIFACT_INVALID`, zero assets and zero published bytes; a mixed source+preview result is still published and its Job/Asset/Inspection documents validate. |
| **R08** | A 1×1 RGB PNG with correct CRCs and an empty image stream imported with 201 | `test_incomplete_png_scanlines_are_rejected_by_the_import_boundary[empty-idat\|short-scanline\|extra-scanline]`; guard: `test_valid_png_is_accepted_after_scanline_validation` | `tests/core/test_media_validation.py` (R08 cases) | The decompressed stream length was never compared with the declared layout. Now 422, no asset row and no incoming temp. |
| **R09** | A legacy NULL-fingerprint queued row ran with a changed model definition | `test_legacy_row_with_a_changed_model_is_not_executed`; guard: `test_legacy_row_with_the_same_model_runs_and_backfills` | `tests/core/test_snapshot.py` (legacy backfill and changed definition) | `_snapshot_error` returned compatible before comparing `model_digest`, so the row adopted the current definition. Now `FAILED/MODEL_UNAVAILABLE`, zero adapter executions, fingerprint stays NULL. |
| **R10** | `getSession` declared a 403 that no request could reach | `test_get_session_scope_matrix`; `test_openapi_matrix.py::test_every_openapi_operation_status_and_required_header` | — | `GET /v1/session` had no scope check: a bearer without `session` got 200. Now 200 (operator bearer or cookie), 403 (authenticated, no scope), 401 (missing/invalid); the matrix exception list is gone. |

## Preserved previous audit regressions

The W6 release gates from `tests/integration/AUDIT_REGRESSIONS.md` are kept and
still run in the standard command; none were weakened:

| Evidence | Test |
|---|---|
| Same-store second real process is refused without serving or mutating state | `test_process_lifecycle.py::test_second_real_process_on_the_same_root_refuses_and_preserves_state`, `test_objects_are_untouched_by_a_refused_second_process` |
| Real SIGKILL interrupts RUNNING, resumes QUEUED, preserves SUCCEEDED | `test_process_lifecycle.py::test_sigkill_restart_interrupts_running_resumes_queued_and_preserves_succeeded` |
| Durable LOADING is visible over REST before a restart | `test_process_lifecycle.py::test_loading_is_visible_over_rest_and_a_restart_interrupts_it`, `test_audit_regressions.py::test_loading_is_visible_over_rest_then_cancel_is_terminal` |
| Corrupt registered object, tombstone unlink + restart retry | `test_audit_regressions.py::test_corrupt_registered_object_is_a_safe_error_not_the_bytes`, `test_tombstone_unlinks_the_file_and_survives_a_restart` |
| Shipped config: same-origin login, unlisted Host rejected | `test_audit_regressions.py::test_shipped_config_logs_in_same_origin_and_rejects_an_unlisted_host` |
| Header-only PNG rejected; changed model snapshot not executed | `test_audit_regressions.py::test_header_only_png_is_rejected_by_the_import_boundary`, `test_queued_job_with_a_changed_model_snapshot_is_not_executed` |
| Every OpenAPI operation/status/required header, no unreachable-status exception | `test_openapi_matrix.py::test_every_openapi_operation_status_and_required_header` |
| 503 carries `Retry-After` | `test_openapi_matrix.py::test_503_responses_include_the_contractual_retry_after` |
| Wheel contains runtime assets and runs from an empty directory | `tests/core/test_wheel_packaging.py` |
| Real stdio MCP: 12 tools, schemas, error parity, waveform PNG, 512 KiB cap | `tests/e2e/test_mcp_stdio.py` |
| Both engines at 1280×900 and 480×800 | `tests/e2e/test_browser_smoke.py` (4 opt-in cases) |

## Guards (pass on the audited code by design)

These assertions were already true on `58e1d50`; they are kept so a fix cannot
over-reject or lose a working path:

- R01: missing credentials → 503 with zero starts and zero upstream requests.
- R03: a missing sample already failed closed.
- R05: a contended but unexpired claim still publishes.
- R06: a sequential over-cap import is 503 and keeps existing bytes.
- R07: a mixed source+preview result already published successfully.
- R08: a valid checkerboard PNG already imported.
- R09: a legacy row whose digest still matches already backfilled and ran.

## Remaining skips

- `tests/e2e/test_browser_smoke.py` — opt-in (`CREATION_BROWSER_TESTS=1`);
  Playwright is operator-installed and not in `uv.lock`.  Skipped in the
  standard run, executed separately for the release gate.
- A16 (real GPU/NVML/systemd), a real Stable Audio instance and the A14
  product-specific MCP clients remain operator activities; no standard test
  contacts them.
- Stable Audio capability parity between REST and MCP is structural: the MCP
  `get_model` tool returns the `GET /v1/models/{id}/{version}` body verbatim,
  and `tests/e2e/test_mcp_stdio.py` asserts schema equality over the real
  stdio transport for the mock model.  A managed Stable Audio instance cannot
  be placed behind a real MCP subprocess without an operator-provisioned
  service, so R01 pins REST against the adapter declaration and leaves the
  transport parity to A14.
