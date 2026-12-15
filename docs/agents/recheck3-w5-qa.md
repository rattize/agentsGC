# Recheck 0d9a9ea — W5 integration QA (T01–T06)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ACCEPTANCE_TESTS,API_SPEC,JOB_LIFECYCLE}.md`,
`audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-0d9a9ea/verify.py`, `tests/integration/RECHECK_REGRESSIONS.md`,
`tests/integration/RECHECK2_REGRESSIONS.md` and `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `tests/integration/`, `tests/e2e/`, `.github/workflows/` and
`docs/REMEDIATION_PROGRESS.md`. Do not edit application code, `contracts/`,
`audit/`, `web/`, `mcp/`, `config/`, `migrations/`, or other suites
(`tests/core`, `tests/runtime`, `tests/backends`).

## T01–T06 cross-cutting evidence

Add integration regressions driving the real app/Runtime/adapter/store/SQLite
where the finding requires; do not copy the diagnostic's old assertions:

- **T01** graceful shutdown with a held publication, collection and
  claim/input-preparation barrier: the old writer must not change SQLite or
  files after the next owner acquires the store; the lock stays held while
  filesystem I/O is in flight. Include a real second-process graceful hand-off
  (not only SIGKILL), and preserve the existing SIGKILL/second-Core tests.
- **T02** real mock with `store_bytes=101, reserve_bytes=1` → `FAILED/DISK_FULL`,
  zero assets, no staging fragment, sampled `usage()+reserved_bytes <= 100`;
  exact-fit success; concurrent upload/generation and private inputs within
  budget; failure/cancel/restart reclaim.
- **T03** slow `/health` and `/models` crossing the readiness window → no
  load/generate; 401/403 then disconnect → one `/health`, zero `/models`;
  read timeout/cancel; success inside the window → one load/generate and WAV.
- **T04** qualified load then generate 500 → REST and real stdio MCP `get_model`
  both advertise max 3/default 3, 4 s submit rejected with the same error; no
  extra probe/start; failed load keeps 30.
- **T05** held GPU stop: two CPU jobs start/finish and a CPU cancel settles
  while the stop is held; the GPU job does not start again before the stop is
  confirmed; repeat with a quarantine-inducing stop failure.
- **T06** fixed-clock stage changes in one tick → one normal progress write;
  LOADING/RUNNING immediate; success/failure/cancel/requeue leave no marker and
  stale fences are rejected.

Add `tests/integration/RECHECK3_REGRESSIONS.md` mapping T01–T06 to tests.
Preserve R01–R10, S01–S09 and W6 regressions. Update
`tests/integration/KNOWN_ISSUES.md`/`ACCEPTANCE_MATRIX.md` only for status
changes. Do not weaken assertions.

## Verification and records

Run and report:

```sh
UV_OFFLINE=1 uv run --locked --no-sync python contracts/validate.py
UV_OFFLINE=1 uv run --locked --no-sync pytest -q
(cd mcp && UV_OFFLINE=1 uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
UV_OFFLINE=1 CREATION_BROWSER_TESTS=1 uv run --locked --no-sync pytest tests/e2e/test_browser_smoke.py -q
UV_OFFLINE=1 uv run --locked --no-sync pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py
uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit
```

Also run `audit/recheck-0d9a9ea/verify.py` and record the corrected observations
(its exit status is not acceptance). Build/unpack the wheel from an empty
directory with one mock job. Append to `docs/REMEDIATION_PROGRESS.md` the
per-finding test names, before/after reproduction, commands, results, skips,
commits and remaining work; distinguish fixtures from physical measurements and
list A16, real Stable Audio, GitHub Actions, product MCP clients and real
SSH/TLS as unverified operator gates.

Commit on `fix/r3-qa`. Report base/HEAD, files, commands + pass/fail, per-engine
browser results, the T01–T06 map, remaining skips, and any application defect
(owner + reproduction).
