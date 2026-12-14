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

## Environment limitations (not defects)

| Item | Status | Reason / operator action |
|---|---|---|
| A13 browser | **Executed locally (opt-in)** | Playwright Chromium 160 and Firefox 162 passed `tests/e2e/test_browser_smoke.py` at 1280×900 and 480×800. The browser is not a project dependency and the test is excluded from CI; reinstall with `uv pip install playwright && uv run playwright install chromium firefox`. |
| A14 MCP stdio | **Executed after merge** | `mcp/` is part of the repository; run `(cd mcp && uv sync --locked)` then `uv run pytest tests/e2e/test_mcp_stdio.py -q`. |
| A15 real Stable Audio | **Not executed** | Fixture-only coverage in `tests/backends/test_stable_audio_http.py`; a real instance is an operator-provisioned wave-3 gate. |
| A16 real GPU / NVML / systemd | **Never executed** | See the operator conditions in `tests/integration/ACCEPTANCE_MATRIX.md`. |
| Physical asset GC | Deferred | Tombstoned assets keep their files by design (`docs/ASSET_SPEC.md`); only orphan/staging recovery is implemented. |
