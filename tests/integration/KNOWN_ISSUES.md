# Integration known issues

Defects found by the Integration QA role.  Entries are fixed by the owning role
(or by the lead during integration) and kept here as a regression record.

## Resolved during wave 2 integration

### KI-1 — Disabled mock backend returned 404 instead of 503 (was P2)

- **Owner:** Backends (`studio/backends/__init__.py`, `studio/backends/mock/`).
- **Fix:** a disabled mock backend now stays registered; its models are
  advertised with `availability: "disabled"`, `health()` returns `offline`, and
  `load`/`run` raise `MODEL_UNAVAILABLE` defensively.  Submission therefore
  returns `503 MODEL_UNAVAILABLE` as required by A12 / `docs/API_SPEC.md`.
- **Regression test:** `tests/integration/test_api_flow.py::test_disabled_mock_backend_is_503_not_404`.

### KI-2 — Idempotent replay validated the model before the idempotency row (was P3)

- **Owner:** Core (`studio/core/jobs.py::JobRepository.submit`).
- **Fix:** authorization and the idempotency lookup now run before model
  availability.  A replay is re-normalised against the *stored* model snapshot
  (`jobs.model_json`) so the canonical request hash still matches after the
  model was disabled or removed.  The original job is returned with its current
  state; a genuinely different body still yields `409 IDEMPOTENCY_CONFLICT`.
- **Regression test:** `tests/integration/test_failures.py::test_idempotency_replay_after_model_removal`.

## Resolved during the W6 integration

### KI-3 — 503 Unavailable responses omitted the contractual Retry-After (was P2)

- **Owner:** Core (`studio/api/errors.py`).
- **Contract:** `contracts/openapi.yaml` defines the shared `Unavailable`
  response with a `Retry-After` header for both `submitJob` and `importAsset`.
- **Fix:** the public error handlers add `Retry-After: 5` to every 503 unless a
  handler supplied a more specific value.  `MODEL_UNAVAILABLE` and `DISK_FULL`
  now satisfy the contract.
- **Regression test:** `tests/integration/test_openapi_matrix.py::test_503_responses_include_the_contractual_retry_after`
  asserts the header for a disabled model and a full store.

## Open issues found by the W6 matrix

### KI-4 — getSession documented a 403 that no request could reach (resolved in the recheck)

- **Owner:** Core / contract maintainer (`contracts/openapi.yaml`,
  `studio/api/session.py`); regression owned by Integration QA.
- **Observed (W6):** `GET /v1/session` returned 200 for any authenticated
  principal and 401 otherwise. The operation had no scope check, so the
  documented 403 had no reachable path; the matrix recorded it as an
  over-declaration rather than fabricating a 403.
- **Decision (maintainer):** enforce the declared `x-creation-scope: session`
  with the existing `require_scope("session")` dependency instead of changing
  the contract. An operator bearer or cookie session has the scope (200); an
  authenticated bearer without it is 403; missing/invalid authentication stays
  401. `DELETE /v1/session` keeps its cookie-only 403 semantics.
- **Regression:** `tests/integration/test_recheck_regressions.py::test_get_session_scope_matrix`
  and `tests/integration/test_openapi_matrix.py::test_every_openapi_operation_status_and_required_header`
  (the `KNOWN_UNREACHABLE_STATUSES` exception is gone, so 403 is asserted).

## Recheck of `58e1d50` (R01–R10)

The independent recheck findings are closed by F1–F4 and the Core requeue; the
integration-level evidence and the preserved W6 gates are mapped in
[RECHECK_REGRESSIONS.md](RECHECK_REGRESSIONS.md).  This package found no new
application defect while writing the regressions: every failure it observed on
`58e1d50` is one of the recorded R01–R10 findings.  R10 was resolved by the
maintainer's decision to enforce the declared `session` scope (see KI-4).

## Recheck of `2f601bc` (S01–S09)

The G1/G2/G3 corrections are integrated.  The independent diagnostic now prints
the corrected outcomes but still aborts at its old-defect assertions, so its exit
status is not acceptance.  S01–S09 are asserted by
`tests/integration/test_recheck2_regressions.py` and the stdio MCP capability
case in `tests/e2e/test_mcp_stdio.py`; the map is
[RECHECK2_REGRESSIONS.md](RECHECK2_REGRESSIONS.md).  This QA package found no new
application defect while writing those regressions.

## Recheck of `0d9a9ea` (T01–T06)

The W1–W4 corrections are integrated.  The independent diagnostic still aborts
where it asserts the old defect, so its exit status is not acceptance.  T01–T06
are asserted by `tests/integration/test_recheck3_regressions.py`, the graceful
hand-off case in `test_process_lifecycle.py` and the failed-generation MCP case
in `tests/e2e/test_mcp_stdio.py`; the map is
[RECHECK3_REGRESSIONS.md](RECHECK3_REGRESSIONS.md).  This QA package found no
new application defect while writing those regressions.

## Recheck of `2bac20c` (U01–U06)

The Core/Backends/Worker corrections are integrated.  The independent
diagnostic still aborts where it asserts the old defect, so its exit status is
not acceptance.  U01–U06 are asserted by
`tests/integration/test_recheck4_regressions.py`, the two U04 cases in
`tests/e2e/test_mcp_stdio.py` and the preserved owner-suite regressions; the map
is [RECHECK4_REGRESSIONS.md](RECHECK4_REGRESSIONS.md).  This package found one
new application defect (KI-6).

### KI-6 — Stable Audio GET reused the POST Content-Length (resolved, Backends)

- **Owner:** Backends (`studio/backends/stable_audio/__init__.py::_execute`).
- **Observed:** `_execute` passed the POST request headers — including
  `Content-Length` — to `_poll`, `_cancel_upstream`, `_metadata` and
  `_download`.  A real HTTP transport rejected the body-less GET before sending
  it: `h11._util.LocalProtocolError: Too little data for declared
  Content-Length`.  The job settled `FAILED/WORKER_CRASH`.
- **Reproduction:** real app + real `StableAudioAdapter`, a real
  `httpx.AsyncClient` against a loopback Stable Audio fixture, then
  `adapter.load(plan)` and `adapter.run(plan, emit)`.
- **Fix:** the query GETs now receive the auth headers only; Content-Type and
  Content-Length stay on the generate POST.  The real-loopback success
  regression asserts one health, one catalogue, one load, one generate and a
  valid RIFF/WAVE.

## Recheck of 210ad7f (V01–V07)

The Core/Backends/Worker corrections are integrated.  The independent
diagnostic still aborts where it asserts the old defect, so its exit status is
not acceptance.  V01–V07 are asserted by
`tests/integration/test_recheck5_regressions.py`, the V06 parity case in
`tests/e2e/test_mcp_stdio.py` and the preserved owner-suite regressions; the map
is [RECHECK5_REGRESSIONS.md](RECHECK5_REGRESSIONS.md).  This package found no
new application defect while writing those regressions.

## Flaky test observed during the F5 gate

### KI-5 — mixed collect/upload capacity assertion was over-specified (test defect, resolved)

- **Owner:** F4 storage / Core (`tests/core/test_storage_capacity.py`).
- **Observed:** two of five full-suite runs failed with
  `assert ['collect', 'upload'] in (['collect', 'upload-rejected'], ['collect-rejected', 'upload'])`.
- **Analysis:** the budget allowed a serialised interleaving in which both
  writers succeed because the upload temp is transient.  The real invariant
  (`usage() <= limit`, `reserved_bytes == 0`, no temp files) held in every run.
- **Fix:** the test now asserts the capacity invariant and that at least one
  writer succeeds, instead of requiring exactly one winner.  The concurrent
  `put_bytes` regression still proves that two simultaneous reservations cannot
  over-commit.  Twenty consecutive runs pass.

## Environment limitations (not defects)

| Item | Status | Reason / operator action |
|---|---|---|
| A13 browser | **Executed locally (opt-in)** | `CREATION_BROWSER_TESTS=1` now requires both Chromium and Firefox and fails loudly if either engine cannot launch. The suite runs 1280×900 and 480×800, binds to the returned job/asset IDs, and checks PNG decode, WAV/OGG playback, GLB orbit, voxel canvas, progress and cancellation. Playwright remains an operator-installed tool (not in `uv.lock`); install with `uv pip install playwright && uv run playwright install chromium firefox`. |
| A14 MCP stdio | **Executed in the release gate** | `mcp/` is part of the repository; `(cd mcp && uv sync --locked)` then `uv run pytest tests/e2e/test_mcp_stdio.py -q`. The CI release job runs the same real stdio subprocess E2E. |
| A15 real Stable Audio | **Not executed** | Fixture-only coverage in `tests/backends/test_stable_audio_http.py`; a real instance is an operator-provisioned wave-3 gate. |
| A16 real GPU / NVML / systemd | **Never executed** | See the operator conditions in `tests/integration/ACCEPTANCE_MATRIX.md`. |
| Physical asset GC | **Implemented** | Deletion tombstones the row and reclaims the object after in-flight readers finish, retries pending unlinks on restart, and accounts for quarantine capacity. |
