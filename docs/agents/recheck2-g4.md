# Recheck 2f601bc — G4 integration QA (S01–S09)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ACCEPTANCE_TESTS,API_SPEC}.md`,
`audit/recheck-2f601bc/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-2f601bc/verify.py`, `tests/integration/RECHECK_REGRESSIONS.md`,
and `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `tests/integration/`, `tests/e2e/`, `.github/workflows/`.
Do not edit application code, `contracts/`, `audit/`, `docs/`, `web/`, `mcp/`,
`config/`, `migrations/`, or other test suites (`tests/core`, `tests/runtime`,
`tests/backends`).

## S01–S09 integration evidence

Turn the corrected outcomes into assertions (the diagnostic prints but does
not assert, and some cases now abort because the defect is gone):

- S01 delayed readiness → 202, one unit start, health/models, load, exactly one
  generate POST, WAV; persistent refusal → no load/generate and the owned
  worker reclaimed; 401 → no generate; cancellation during readiness.
- S02 matching non-loopback endpoint → degraded, zero unit start/stop/cgroup,
  zero HTTP including `/v1/backends`, CPU app still works.
- S03 global vs binding GPU UUID mismatch → start refused, zero unit/HTTP;
  matching identity works.
- S04 PID turnover + failed pre-stop cgroup + surviving compute →
  `FAILED/CLEANUP_UNVERIFIED`, `QUARANTINED`, clean restart recovers.
- S05 rename/scan barrier → never two saved over cap; usage/reserved invariant;
  normal mixed upload/generation still works.  The old `verify.py` S05 case
  monkeypatches `_finalise_temp` with the old signature; do not copy that
  barrier literally — use the corrected ledger assertions (G3's core test is
  the reference) or adapt the barrier to the new keyword-only arguments.
- S06 first 1s job with observed max 3 → REST/MCP max/default 3/3 immediately;
  4s submit 422; no `/v1/backends` diagnostic GET.
- S07 one missing sample → QUEUED/`gpu_offline` with start/load/run 0; recovery
  → SUCCEEDED; persistent missing → `RESOURCE_WAIT_EXPIRED`.
- S08 5.4s writer contention on a 1s job → FAILED/TIMEOUT, zero assets/files;
  short contention, in-deadline success, cancel ordering.
- S09 indexed PNG without PLTE → 422; corrupt deflate with valid CRC → 422 and
  generated ARTIFACT_INVALID; valid indexed/Adam7 accepted.

Add `tests/integration/RECHECK2_REGRESSIONS.md` mapping S01–S09 to tests.
Preserve all prior R01–R10 and W6 regressions.  Update
`tests/integration/KNOWN_ISSUES.md`/`ACCEPTANCE_MATRIX.md` only for status
changes.  Do not weaken assertions or manufacture status coverage.

## Verification

Run and report:

```sh
uv run --locked --no-sync python contracts/validate.py
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
CREATION_BROWSER_TESTS=1 uv run --no-sync pytest tests/e2e/test_browser_smoke.py -q
```

Also run the real stdio MCP E2E and build/unpack the wheel from an empty
directory with one mock job.  Commit on `fix/g4-qa`.  Report base/HEAD, files,
commands + pass/fail, per-engine browser results, the S01–S09 map, remaining
skips, and any application defect (owner + reproduction).
