# Recheck 2bac20c — QA (U01–U06)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,JOB_LIFECYCLE,API_SPEC}.md`,
`prompts/agent-tests.md`,
`audit/recheck-2bac20c/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-2bac20c/reproduce.py`,
`tests/integration/{RECHECK_REGRESSIONS,RECHECK2_REGRESSIONS,RECHECK3_REGRESSIONS}.md`
and `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `tests/integration/`, `tests/e2e/`, `.github/workflows/` and
`docs/REMEDIATION_PROGRESS.md`. Do not edit application code, `contracts/`,
`audit/`, `web/`, `mcp/`, `config/`, `migrations/`, or other suites
(`tests/core`, `tests/runtime`, `tests/backends`).

## U01–U06 cross-cutting evidence

The diagnostic `audit/recheck-2bac20c/reproduce.py` reproduces the defects on
`2bac20c`; its exit status is not acceptance.  Assert the corrected outcomes:

- **U01** stop the real final SQL `COMMIT` (or use the Core commit-guard
  barrier), close the old ASGI lifespan, and assert a second Container cannot
  acquire the real store lock while the writer is held (`StoreLocked`); after
  release it acquires and sees no write that happened after hand-off.  Hold
  collection past a 0.1 s shutdown grace and assert the same lock ordering:
  the old staging is removed only after the copy ends, the next owner recovers
  without touching old files, and SIGKILL/second-Core/graceful hand-off
  regressions stay green.
- **U02** a native child spawned through `spawn_worker` writes 101 B directly
  into a 64 B store: `FAILED/DISK_FULL`, zero assets, no staging/object
  fragment, and a sampler never observes `usage()+reserved_bytes > 64`.
  Normal mock/Stable Audio, exact-fit, concurrent upload/private input and
  cancel/restart reclaim still pass.  The audit's raw
  `asyncio.create_subprocess_exec` bypass is a documented residual: the
  supported native boundary is `spawn_worker`; assert that bypass is charged
  and rejected at collection, not that it is stopped mid-write.
- **U03** a real loopback server that streams a body every ~35 ms with a
  120 ms readiness window → readiness fails near the window, only `/health`
  (no `/models`), zero load/generate, `MODEL_UNAVAILABLE`; a 35 ms window with
  persistent connection refusal sends exactly one `/health`; a success just
  inside the window still performs one load and one generate with a valid WAV.
- **U04** qualify 3 s, then `/v1/backends` sees health 20 s + catalogue 503:
  REST and real stdio MCP `get_model` still advertise 3/3; a 4 s submit is
  never accepted (the healthy 3 s state returns 422, and the degraded backend
  may return 503 `MODEL_UNAVAILABLE` before validation).  A fully ok re-probe
  with 20 s publishes 20; a failed load keeps 30; no extra probe/start.
- **U05** two CPU fences and a fixed clock; pause one job's marker expiry
  before the pop, record A's new progress, resume: A accepts exactly one
  normal update, the second same-tick update is refused, revision +1; state
  transitions stay immediate and terminal/requeue markers stay empty.
- **U06** hold SQLite `BEGIN IMMEDIATE` ~400 ms, start a real Dispatcher tick
  and a 20 ms loop callback: the callback runs well before release (assert a
  small bound, e.g. < 0.15 s), the tick completes after release, and the
  publication deadline case still ends `FAILED/TIMEOUT` with zero assets.

Add `tests/integration/RECHECK4_REGRESSIONS.md` mapping U01–U06 to tests.
Preserve R01–R10, S01–S09, T01–T06 and W6 regressions.  Update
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

Also run `audit/recheck-2bac20c/reproduce.py` and record the corrected
observations (not its exit status), build/unpack the wheel from an empty
directory with one mock job, and run the U06 contention/deadline case several
times.  Append to `docs/REMEDIATION_PROGRESS.md` the per-finding test names,
before/after reproduction, commands, results, skips, commits and remaining
work; distinguish fixtures from physical measurements and list A16, real
Stable Audio, physical ENOSPC/power loss, GitHub Actions, product MCP clients
and real SSH/TLS as unverified operator gates.

Commit on `fix/r4-qa`.  Report base/HEAD, files, commands + pass/fail,
per-engine browser results, the U01–U06 map, remaining skips, and any
application defect (owner + reproduction).
