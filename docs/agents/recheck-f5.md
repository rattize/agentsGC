# Recheck F5 — session contract and cross-cutting QA (R10, R01–R09 evidence)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{API_SPEC,SECURITY,ACCEPTANCE_TESTS}.md`,
`audit/recheck-58e1d50/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-58e1d50/verify.py`, `docs/REMEDIATION_PROGRESS.md`, and the
previous `tests/integration/AUDIT_REGRESSIONS.md`.

Owned paths: `studio/api/session.py`, `tests/integration/`, `tests/e2e/`,
`.github/workflows/`.
Do not edit `studio/app.py`, `studio/core/`, `studio/storage/`, `studio/runtime/`,
`studio/backends/`, `studio/api/{assets,catalog,errors}.py`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## R10 — make GET /v1/session match its declared 403

The contract declares `x-creation-scope: session` and a 403 for `getSession`,
but the implementation only authenticates, so 403 is unreachable.  Choose the
scope-enforcement correction (the maintainer decision): require the `session`
scope for `GET /v1/session` using the existing `require_scope("session")`
dependency.  Preserve the cookie flow: an operator cookie session has the
scope and returns 200; an authenticated bearer without `session` returns 403;
missing/invalid auth returns 401.  Add tests for all three and update the
OpenAPI matrix to remove the `KNOWN_UNREACHABLE_STATUSES` exception for
`getSession` so 403 is actually asserted.  `DELETE /v1/session` keeps its
cookie-only 403 semantics.

Do not edit the contract.  If you believe enforcing the scope is wrong,
report it instead of changing the contract.

## Cross-cutting QA

After the F1–F4 branches are integrated (the lead will tell you the HEAD),
turn every recheck finding into a regression that fails on the pre-fix code
and passes here, using the real application/runtime paths where the finding
requires it:

- R01 managed Stable Audio cold start: stopped unit → 202 → one unit start →
  authenticated health/revision/cache → WAV publication; idle then cold again;
  missing credentials → 503/zero starts; observed max/default in REST and MCP.
- R02 mismatched unit/UUID/endpoint → no runtime start/stop/reclaim/health
  connection; CPU control plane still serves.
- R03 admission changes between `admit` and `execute` → zero start/load/run.
- R04 unknown pre-stop cgroup + surviving compute → quarantine, not success;
  clean restart recovers.
- R05 real writer contention → FAILED/TIMEOUT, zero assets/files.
- R06 concurrent writers cannot exceed the store budget; over-cap 503; no
  partial files; restart reclaims.
- R07 preview-only → FAILED/ARTIFACT_INVALID, zero assets; mixed source/preview
  Job validates.
- R08 empty/short/extra PNG scanlines rejected; valid PNG accepted.
- R09 legacy NULL-fingerprint row with changed model → FAILED/MODEL_UNAVAILABLE,
  zero adapter executions.
- R10 getSession 200/401/403 matrix.
- Preserve the previous audit regressions (same-store second Core, SIGKILL,
  LOADING, corrupt object, tombstone, Host/Origin, wheel, MCP stdio, browser).

Add a concise `tests/integration/RECHECK_REGRESSIONS.md` mapping R01–R10 to
the tests.  Update `KNOWN_ISSUES.md`/`ACCEPTANCE_MATRIX.md` only where the
recheck changes the status.

## Verification

Run and report:

```sh
uv run --locked --no-sync python contracts/validate.py
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
CREATION_BROWSER_TESTS=1 uv run --no-sync pytest tests/e2e/test_browser_smoke.py -q
```

Also build/unpack the wheel from an empty directory and run one mock job if the
gate is not already covered.  Commit on `fix/r5-qa`.  Report base/HEAD, files,
commands + pass/fail, per-engine browser results, the R01–R10 map, remaining
skips and any application defect (owner + reproduction).
