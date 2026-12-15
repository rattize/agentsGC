# Recheck 210ad7f — QA (V01–V07)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,JOB_LIFECYCLE,API_SPEC}.md`,
`prompts/agent-tests.md`,
`audit/recheck-210ad7f/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-210ad7f/reproduce.py`,
`tests/integration/{RECHECK_REGRESSIONS,RECHECK2_REGRESSIONS,RECHECK3_REGRESSIONS,RECHECK4_REGRESSIONS}.md`
and `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `tests/integration/`, `tests/e2e/`, `.github/workflows/` and
`docs/REMEDIATION_PROGRESS.md`. Do not edit application code, `contracts/`,
`audit/`, `web/`, `mcp/`, `config/`, `migrations/`, or other suites.

## V01–V07 cross-cutting evidence

The diagnostic `audit/recheck-210ad7f/reproduce.py` reproduces the defects on
`210ad7f`; its exit status is not acceptance.  Assert the corrected outcomes:

- **V01** hold a real `POST /v1/assets` import at the object-directory barrier,
  cancel it, start shutdown; a second Container gets `StoreLocked` while the
  thread is held; after release no object directory appears after hand-off and
  the next owner acquires only then.  Keep the publication/collection/
  preparation/SIGKILL hand-off cases.
- **V02** cap 64 B: a native child that sends/writes two 48 B artifacts through
  the supported boundary → `FAILED/DISK_FULL`, zero assets, no staging/object
  fragment, independent filesystem stat and ledger never exceed 64; a valid
  79 B artifact + placement fits 158; concurrent upload/private input/placement
  and cancel/restart reclaim.  A direct-write child is denied before writing.
- **V03** parent exits 0 leaving a forked descendant; `wait()` does not return
  until the descendant is reaped, reservation 0, staging removed, and releasing
  the descendant cannot recreate staging; cancel/shutdown variants; no
  unrelated process signalled.
- **V04** real SQLite `BEGIN IMMEDIATE` during the first GPU recovery slot
  release; after release 3 ticks free the slot and the next GPU job is admitted;
  no quarantine flag is cleared before the durable release.
- **V05** hold `BEGIN IMMEDIATE` ~400 ms, run the real timeout path and a
  loopback GET: 20 ms callback/GET progress; after release
  `FAILED/TIMEOUT`, zero assets; a cancel persisted before the deadline wins.
- **V06** hold `/models/load`, run a degraded diagnostic (health 20 s,
  catalogue 503), release: published bound 3, `adapter.qualified` true,
  `last_health["max_duration"] == 20` and `qualified is False`; no extra
  probe/start; REST/MCP parity.
- **V07** fixed clock, writer held after the first sample, advance 2 s, release
  and send two ordinary updates: exactly one persisted/revision +1; state
  transitions immediate; terminal markers empty.

Add `tests/integration/RECHECK5_REGRESSIONS.md` mapping V01–V07 to tests.
Preserve R01–R10, S01–S09, T01–T06, U01–U06 and W6 regressions.  Update
`tests/integration/KNOWN_ISSUES.md`/`ACCEPTANCE_MATRIX.md` only for status
changes.  Do not weaken assertions.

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

Also run `audit/recheck-210ad7f/reproduce.py` and record the corrected
observations (not its exit status), build/unpack the wheel from an empty
directory with one mock job, and repeat the V04/V05/V07 contention cases several
times.  Append to `docs/REMEDIATION_PROGRESS.md` the per-finding test names,
before/after reproduction, commands, results, skips, commits and remaining
work; distinguish fixtures from physical measurements and list A16, real
Stable Audio, physical ENOSPC/power loss, GitHub Actions, product MCP clients
and real SSH/TLS as unverified operator gates.

Commit on `fix/r5-qa`.  Report base/HEAD, files, commands + pass/fail,
per-engine browser results, the V01–V07 map, remaining skips, and any
application defect (owner + reproduction).
