# Integration known issues

Defects are recorded here by the Integration QA role.  They are **not** fixed
in this branch: the owning role must change application code.  Each entry has a
minimal reproduction, expected versus actual behaviour, severity and owner.

## KI-1 — A disabled mock backend returns 404 instead of 503 (P2)

- **Owner:** Backends (`studio/backends/__init__.py::build_adapters`) with a
  Core contract question (`studio/core/jobs.py::JobRepository.submit` already
  contains the 503 branch).
- **Affected acceptance:** A12 (inactive backend 503), `docs/API_SPEC.md`
  ("configured but unavailable is 503").
- **Reproduction:**

  ```python
  config = base_config(backend_enabled=False)   # mock backend has enabled: false
  # POST /v1/jobs with model mock-image/1 and an Idempotency-Key
  ```

- **Expected:** `503 MODEL_UNAVAILABLE` (the backend is configured but
  inactive, and `JobRepository.submit` explicitly checks `enabled`).
- **Actual:** `404 NOT_FOUND`.  `build_adapters` drops the disabled mock
  backend entirely, so its models never reach the registry and the Core 503
  branch is unreachable for mock.
- **Test:** `tests/integration/test_api_flow.py::test_disabled_mock_backend_is_503_not_404`
  (`xfail(strict=True)`; it turns into a failure when the defect is fixed, which
  is the prompt to remove the marker).
- **Note:** the same A12 requirement is exercised successfully with a disabled
  `stable-audio` backend (`test_inactive_backend_returns_503`), because that
  adapter is registered with `availability: disabled`.

## KI-2 — Idempotent replay validates the model before the idempotency row (P3)

- **Owner:** Core (`studio/core/jobs.py::JobRepository.submit`).
- **Affected acceptance:** A03 (idempotent submit), A12 (replay must not consume
  a new admission slot).
- **Reproduction:** submit a job with key `K`; stop the app; disable or remove
  the model/backend in the configuration; restart on the same data directory;
  replay key `K` with the identical body.
- **Expected:** `202` with the original job id and current state, as required by
  `docs/API_SPEC.md` ("same principal/operation key returns the original
  identifier").
- **Actual:** `404 NOT_FOUND` (model removed) or `503 MODEL_UNAVAILABLE`
  (model disabled).  The model lookup and availability check run before
  `_idempotency_row`.
- **Test:** `tests/integration/test_failures.py::test_known_idempotency_replay_after_model_removal`
  (`xfail(strict=True)`).
- **History:** already listed in `docs/PROGRESS.md` under "Open issues"; the
  integration suite now has a concrete regression test.

## Environment limitations (not defects)

| Item | Status | Reason / operator action |
|---|---|---|
| A13 browser | **Skipped** | `web/` is not in this worktree and Playwright is not installed. Run `uv pip install playwright && uv run playwright install chromium`, build/serve `web/`, then `CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=http://127.0.0.1:4173 uv run pytest tests/e2e/test_browser_smoke.py -q`. |
| A14 MCP stdio | **Skipped** | `mcp/pyproject.toml` is absent (parallel branch). After merge: `(cd mcp && uv sync --locked)` then `uv run pytest tests/e2e/test_mcp_stdio.py -q`. The test assumes `CREATION_API_BASE` and a token-file environment variable (`CREATION_TOKEN_FILE`, with `CREATION_TOKEN_PATH`/`CREATION_API_TOKEN_FILE` also set) per `docs/MCP_SPEC.md`; update the test if the MCP launcher uses different names. |
| A15 real Stable Audio | **Not executed** | Fixture-only coverage in `tests/backends/test_stable_audio_http.py`; a real instance is an operator-provisioned wave-3 gate. |
| A16 real GPU / NVML / systemd | **Never executed** | See the operator conditions in `tests/integration/ACCEPTANCE_MATRIX.md`. |
| Physical asset GC | Deferred | Tombstoned assets keep their files by design (`docs/ASSET_SPEC.md`); only orphan/staging recovery is implemented. |
