# Remediation W6 — Integration QA and release gate

You are the Integration QA remediation agent. Work only in the assigned
worktree. Read `audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-19 and
all cross-cutting), `audit/REQUIREMENTS_MATRIX.md`, `audit/TEST_RESULTS.md`,
`audit/REMEDIATION_PLAN.md` (W6), and the W1–W5 reports in
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `tests/integration/`, `tests/e2e/`, `.github/workflows/`.

Forbidden: application code, `studio/`, `web/`, `mcp/`, `contracts/`,
`config/`, `migrations/`, root dependencies, other suites (`tests/core`,
`tests/runtime`, `tests/backends`), `audit/`, `docs/`.

## CS-19 — evidence must match the claim

1. **Browser (A13)**: when `CREATION_BROWSER_TESTS=1`, require **both**
   Chromium and Firefox (fail, do not silently continue, if an engine cannot
   launch). Run 1280×900 and 480×800. Bind to the job/asset IDs returned by the
   flow (no "first card" drift): assert PNG `naturalWidth > 0`, WAV/OGG
   `currentTime` advances after play, GLB `model-viewer` loads and orbit
   changes the camera, voxel canvas renders, progress appears and cancel
   reaches `CANCELLED`. Report each engine/viewport result independently.
2. **Process-level regressions**: a real child process opens the same data root
   twice (second must fail without touching the first's jobs/slots/objects);
   SIGKILL a real server with active jobs and assert INTERRUPTED/RESTARTED,
   QUEUED resume, SUCCEEDED preserved; LOADING is visible through REST; a
   changed model snapshot is not executed.
3. **MCP**: keep the real stdio subprocess E2E, extend it to the 12 tools,
   model schemas, error parity, waveform PNG inline and the real 512 KiB byte
   cap (exact and over). Fail on fixture-module exceptions.
4. **Contract matrix**: for every OpenAPI operation compare status codes and
   required headers (Location, WWW-Authenticate, Retry-After, Content-Range,
   Accept-Ranges, nosniff) and the error envelope; include negative paths.
5. **CI**: include the real stdio E2E in the release job; add an opt-in
   browser job (install Playwright chromium+firefox) that runs both engines.
   Keep A16 out of CI.
6. **Lint**: fix `mcp/tests/test_tools.py` F821 (`PNG_MAGIC`) in your own test
   copy only if MCP has not fixed it; otherwise report. Record configured vs
   ad hoc Ruff checks.

## Regression mapping

Turn every line of the `audit/TEST_RESULTS.md` failure log into a test that
fails on `a6073a2` and passes on the remediated HEAD:

- header-only PNG 201; corrupt object 200; tombstone file remains; same-store
  second Core interrupts; shipped config login 403 / unlisted Host 200;
  cleanup with observer unavailable succeeds; unit start failure leaves active
  unit and next admission allowed; idle deadline reuse; Stable Audio empty
  models/limit 3 still ready with max 30; changed model queued job succeeds;
  LOADING stays PREPARING; mislabeled bytes succeed after the deadline;
  inspection bytes from adapter metadata.

Use fixtures/temporary stores, no network/CUDA, and do not weaken assertions.

## Verification

```sh
uv run --locked --no-sync pytest tests/integration -q
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
```

Run the opt-in browser suite with both engines and record the exact commands.
Commit on `fix/w6-qa`. Report base/HEAD, files, commands, per-engine results,
remaining skips with reasons, and any application defect found (do not fix it;
report the owner and reproduction).
