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

### KI-4 — getSession documents a 403 that no request can reach (informational)

- **Owner:** Core / contract maintainer (`contracts/openapi.yaml`,
  `studio/api/session.py`).
- **Observed:** `GET /v1/session` returns 200 for any authenticated principal
  and 401 otherwise. The operation has no scope check, so the documented 403
  has no reachable path. The matrix records this as an over-declaration rather
  than fabricating a 403.

## Environment limitations (not defects)

| Item | Status | Reason / operator action |
|---|---|---|
| A13 browser | **Executed locally (opt-in)** | `CREATION_BROWSER_TESTS=1` now requires both Chromium and Firefox and fails loudly if either engine cannot launch. The suite runs 1280×900 and 480×800, binds to the returned job/asset IDs, and checks PNG decode, WAV/OGG playback, GLB orbit, voxel canvas, progress and cancellation. Playwright remains an operator-installed tool (not in `uv.lock`); install with `uv pip install playwright && uv run playwright install chromium firefox`. |
| A14 MCP stdio | **Executed in the release gate** | `mcp/` is part of the repository; `(cd mcp && uv sync --locked)` then `uv run pytest tests/e2e/test_mcp_stdio.py -q`. The CI release job runs the same real stdio subprocess E2E. |
| A15 real Stable Audio | **Not executed** | Fixture-only coverage in `tests/backends/test_stable_audio_http.py`; a real instance is an operator-provisioned wave-3 gate. |
| A16 real GPU / NVML / systemd | **Never executed** | See the operator conditions in `tests/integration/ACCEPTANCE_MATRIX.md`. |
| Physical asset GC | **Implemented** | Deletion tombstones the row and reclaims the object after in-flight readers finish, retries pending unlinks on restart, and accounts for quarantine capacity. |
