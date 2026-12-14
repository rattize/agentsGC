# Acceptance traceability (A01–A17)

Legend:

- **Executed** — runs in the standard integration command and passed in this
  worktree.
- **Delegated** — owned by another role's suite; executed by the full
  `uv run pytest` command, not duplicated here.
- **Opt-in** — implemented but excluded from the standard command; skipped in
  this environment because the browser or MCP package is not installed.
- **Skipped** — never executed here; the exact operator conditions are listed.

Standard command:

```sh
uv sync --locked --extra test
uv run pytest tests/core tests/runtime tests/backends tests/integration
```

| ID | Status | Concrete evidence |
|---|---|---|
| **A01** contract | **Executed** | `tests/integration/test_contracts.py`: `test_repository_contract_validator_passes`, `test_examples_match_the_shared_schemas`, `test_fixture_media_is_structurally_valid`, `test_mcp_tool_mapping_matches_openapi_operations`, `test_openapi_response_kinds_are_covered_by_this_suite`, `test_app_route_table_matches_contract`, `test_fake_api_response_kinds_validate`, `test_mock_app_response_kinds_validate`. Validates OpenAPI 3.1, external schema refs, Draft 2020-12 examples, all 12 JSON response kinds, the MCP operationId subset, and the app route table. |
| **A02** sharing and auth | **Executed** | `tests/integration/test_api_flow.py`: `test_auth_matrix` (401/403/404, missing project 422, unknown path 404), `test_operator_and_agent_share_jobs_and_assets` (cross-principal reads in `demo`, 404 in `lab`), `test_session_cookie_origin_and_revocation` (HttpOnly/SameSite=Strict/Path=/v1, exact Origin on login and cookie writes, Bearer cannot delete, revocation), `test_token_rotation_invalidates_existing_sessions` (old cookie 401 after rotation). MCP/GUI sharing: `tests/e2e/test_mcp_stdio.py::test_mcp_stdio_round_trip` (opt-in) and `tests/e2e/test_browser_smoke.py` (opt-in). |
| **A03** submission | **Executed** | `test_api_flow.py`: `test_submit_is_idempotent_and_rejects_conflicts` (same key/body → same id, different body → 409, one row), `test_submit_schema_actor_and_priority_rules` (422 missing/undefined/actor spoof/short key, 404 unknown model, agent interactive downgraded, 202+Location); `test_failures.py`: `test_double_submit_race_creates_one_job`, `test_double_submit_race_with_different_content_has_one_winner`. |
| **A04** exclusivity/fairness | **Executed** | `test_api_flow.py`: `test_gpu_lane_is_exclusive_and_cancellation_is_clean` (GPU slot count ≤ 1, `RESERVED` active job, queued second/third), `test_cpu_lane_runs_two_jobs_concurrently` (two RUNNING at once), `test_interactive_fairness_after_three_interactive_jobs` (I1, I2, I3, normal, I4). Runtime-level admission is also covered by `tests/runtime/test_admit.py` (delegated). |
| **A05** cancellation | **Executed** | `test_api_flow.py`: `test_gpu_lane_is_exclusive_and_cancellation_is_clean` (QUEUED → immediate CANCELLED; RUNNING → CANCELLING → CANCELLED; zero artifacts), `test_cancel_at_the_post_processing_commit_barrier` (success CAS barrier; files discarded), `test_cancel_at_the_loading_barrier_with_a_scripted_runtime`, `test_success_first_makes_a_later_cancel_idempotent`; `test_failures.py`: `test_cancel_wins_at_the_success_cas`, `test_concurrent_cancel_and_success_leave_one_consistent_terminal_state` (exactly one terminal state; artifacts fully present or absent). Stale-fence/progress rules are delegated to `tests/core/test_dispatch.py`. |
| **A06** recovery | **Executed** | `test_api_flow.py`: `test_restart_interrupts_in_flight_and_resumes_queued` (RUNNING → INTERRUPTED/RESTARTED, QUEUED resumes and succeeds, SUCCEEDED retained, slots/fences cleared, staging removed, orphan quarantined), `test_restart_recovers_every_non_terminal_state` (PREPARING/LOADING/RUNNING/POST_PROCESSING/CANCELLING all → INTERRUPTED); `test_failures.py`: `test_crash_between_placement_and_commit_leaves_no_partial_publication` (no asset rows, all placed objects quarantined, next job succeeds). |
| **A07** physical boundary mock | **Delegated** | `tests/runtime/test_admit.py`, `test_observer.py`, `test_lock.py`, `test_status.py`, `test_units.py` (Runtime owner). Executed by the full suite; not duplicated in integration. |
| **A08** runtime recovery | **Delegated** | `tests/runtime/test_execute.py`, `test_idle.py`, `test_recovery.py`, `test_cancel.py`, `test_fences.py` (Runtime owner). Executed by the full suite. |
| **A09** asset commit | **Executed** | `test_api_flow.py`: `test_import_and_generate_round_trip`, `test_previews_and_provenance_links`, `test_tombstone_used_input_and_derived_assets` (used-input 409, tombstone 404/204, derived preview survives, provenance retained); `test_failures.py`: `test_crash_between_placement_and_commit_leaves_no_partial_publication`, `test_missing_object_content_is_reported_and_audited` (500 + `asset_missing` audit). |
| **A10** safe I/O | **Executed** | `test_api_flow.py`: `test_range_requests_and_download_headers` (200/206/416, Content-Range, nosniff, attachment), `test_unsafe_imports_do_not_mutate_other_assets` (bad filename, empty, unsupported, truncated PNG, GLB external URI, voxel out-of-range/duplicate, wrong content type), `test_disk_full_and_oversize_do_not_mutate_other_assets`, `test_storage_rejects_symlinks_hardlinks_and_escapes`; `test_failures.py`: `test_disk_full_and_oversized_upload_leave_existing_assets_intact`. |
| **A11** asset compatibility | **Executed** | `test_api_flow.py`: `test_audio_mesh_and_voxel_artifacts_parse` (independent `wave`, GLB header/JSON, Voxel schema + cell bounds), `test_same_seed_and_prompt_produce_the_same_bytes`, `test_import_and_generate_round_trip`, `test_previews_and_provenance_links`. Video remains optional per `docs/MVP_SCOPE.md`. |
| **A12** API operations | **Executed** | `test_api_flow.py`: `test_cursor_tampering_and_scope_mismatch`, `test_rate_limit_retry_after_and_idempotent_replay`, `test_inactive_backend_returns_503` (disabled `stable-audio`), `test_disabled_mock_backend_is_503_not_404` (disabled mock), `test_wait_reason_is_a_public_enum`, `test_tag_replacement_and_validation`; `test_failures.py`: `test_http_error_envelope_matrix` (401/403/404/409/422/429/503) and `test_idempotency_replay_after_model_removal`. |
| **A13** GUI | **Opt-in / skipped** | `tests/e2e/test_browser_smoke.py` covers login, generate, completion/cancel, asset preview and GLB/voxel viewers at 1280×900 and 480×800. `web/` is present and its Vitest suite passes (34 tests); the browser test is skipped because Playwright is not installed. Operator command: `uv pip install playwright && uv run playwright install chromium`, build/serve `web/`, then `CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:8765 uv run pytest tests/e2e/test_browser_smoke.py -q`. Browser results must be recorded per browser when actually run. |
| **A14** MCP | **Executed** | `tests/e2e/test_mcp_stdio.py` starts a local mock API and the real `creation-mcp` subprocess; covers initialize, tools/list, submit, poll, inspect/export, cancel, protocol-only stdout and 401/403/404/409/422/429/503 error parity (2 passed). `mcp/` also has 101 unit/stdio tests. Fixed-version OpenCode/Codex/Claude Code client runs are recorded in `mcp/clients/README.md` as client evidence. |
| **A15** Stable Audio HTTP | **Delegated** | `tests/backends/test_stable_audio_http.py` (Backends owner): load/queued/progress/cancel/unload/metadata/download, timeout, disconnect, 409/429, exactly one POST, lost POST → `UPSTREAM_UNKNOWN`, token never logged. Executed by the full suite; a real service is not contacted. |
| **A16** real hardware | **Skipped — never executed** | Requires all of the following operator conditions: a dedicated operator-approved systemd unit and existing model cache (no new weight download); a recorded temperature, free MiB and cgroup at each measurement; a short WAV plus warm reuse, cancel, and failure-stop; idle expiry leaves the unit inactive, the cgroup empty and the managed CUDA context absent from NVML, with free MiB recorded before/after; switching `reuse_key` across two managed profiles that share the cache, recording the old-unit reclaim before the next load; waiting without stopping an external LLM process and re-evaluating admission after it releases the GPU; a GET health re-check of the existing single service; measured GPU-profile limits and a safety margin. Not run in CI and not claimed. |
| **A17** model-free | **Executed** | `test_api_flow.py::test_model_free_import_and_offline_pipeline`: subprocess import of `studio.app` proves no torch/diffusers/transformers/stable_audio/tensorrt; a full image/audio/mesh/voxel pipeline succeeds with an empty model directory and `socket.connect`/`create_connection` blocked. Also `tests/core/test_import_boundary.py` (delegated). |

## Notes

- Every standard integration test creates a fresh temporary data directory and
  configuration file; no test reuses another test's SQLite database, object
  store, rate-limit window or session.
- A16 is never part of CI.  The Python CI job also excludes the
  `live_gpu`/`network`/`browser` markers and does not collect `tests/e2e`.
- A15 and A07/A08 are not re-implemented here: their owning suites are part of
  the full standard command and are referenced so the matrix has no gaps.
