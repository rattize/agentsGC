# Recheck 2bac20c — Core (U01, U05, U06)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,JOB_LIFECYCLE,DATABASE_SPEC}.md`,
`prompts/agent-core.md`,
`audit/recheck-2bac20c/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-2bac20c/reproduce.py`.

Owned paths: `studio/core/`, `studio/app.py`, `tests/core/`. Do not edit
`studio/storage/`, `studio/backends/`, `studio/runtime/`, `studio/api/`,
`web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.
A separate Worker-budget package owns `studio/storage/` and
`studio/backends/paths.py`; Backends owns `studio/backends/stable_audio/`.

## U01 (High) — hand-off only after real writes finish

The audit stops a thread at the final `COMMIT` after the last ownership check,
ends the old ASGI lifespan, and lets a second Container acquire the real flock;
the old thread then commits `POST_PROCESSING -> SUCCEEDED` and 2 assets.  In a
second case a collection held past the 0.1 s shutdown grace lets the new owner
acquire while the old cleanup later deletes 2 staging files.

- Serialise the **final ownership check and `COMMIT`** with a process-wide
  commit lock in `Database` (for example `threading.Lock` + a
  `commit_guard()` context manager).  `Container.release_store()` must acquire
  the same guard before deactivating ownership and releasing the flock, so a
  writer that already passed the check finishes before hand-off.
- Track the publication executor (`assets.publish_success` in
  `_execute_inner`) with `Dispatcher._io` (the existing `_FenceIO`) so
  `Dispatcher.close()` waits for it.  Do not release the lock on the shutdown
  grace timeout while any tracked writer/cleanup is still running: after the
  grace, keep waiting (log sanitised) until the real I/O ends.  The audit's
  new expectation is that the second Container gets `StoreLocked` while the
  old collection/commit is held, then acquires only after it finishes.
- Keep deferred staging cleanup: the tree may only be removed after the
  collect/private-input copy for that fence really ended.  A timed-out
  `_io.wait` must not lead to `container.close()` releasing ownership.
- Preserve SIGKILL recovery, second-Core refusal, cancellation, deadlines and
  fence ordering.

Regressions (fail on the base, pass after the fix):

1. Commit gate: hold the real final `COMMIT`, close the lifespan, assert a
   second Container cannot acquire (`StoreLocked`), release, then the second
   owner acquires and sees the completed state (or an explicitly aborted
   writer with no rows/assets); no update occurs after hand-off.
2. Collection past a 0.1 s grace: the second owner gets `StoreLocked` while
   the copy is held; after release the old staging is gone, no new owner files
   are touched, and recovery works.
3. Keep the real-process graceful hand-off and SIGKILL tests green.

## U05 (Low) — concurrent progress marker expiry

Two CPU fences, fixed clock.  B selects A's old marker for expiry, pauses
before popping; A records a new ordinary progress, then B resumes and deletes
the new marker; A's next same-tick update passes (revision +2).  Serialise
marker expiry, decision, update and terminal cleanup with one lock (RLock is
fine because terminal transitions also clear markers).  With two fences A's
normal update is accepted once, the second same-tick update is refused, and
revision increases by 1.  Keep immediate state transitions and terminal
cleanup.  Add the paused-before-pop barrier regression.

## U06 (Medium) — DB writer waits off the event loop

`Dispatcher.tick()` calls `expire_wait_deadlines` synchronously; with a writer
lock held the 20 ms event-loop callback ran after 431 ms.  The standard
deadline test also occasionally fails at `_schedule_lane -> jobs.claim` with
`database is locked`.

- Run the expiry write (and any other tick DB write/claim that can wait on
  SQLite) in a worker thread through the U01 I/O tracker.  Keep reads that
  cannot block in WAL mode as they are, but a claim busy error must not abort
  the tick: catch `sqlite3.OperationalError` (`locked`/`busy`) around the
  claim/free-slot path, return and retry on the next tick.
- The tick must keep a short transaction and bounded retry; the publication
  deadline path (`FAILED/TIMEOUT`, zero assets) must still work.
- Regression: hold `BEGIN IMMEDIATE` ~400 ms, start a real `Dispatcher.tick()`
  and a 20 ms loop callback; the callback runs well before the holder releases
  (assert a small bound, e.g. < 0.15 s), and after release the tick completes.
  Add a contention case where another lane's claim competes with the
  publication CAS and the deadline test still settles TIMEOUT with zero assets.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass.  Run the
deadline test repeatedly (e.g. 10×) to catch the old flake.  Commit on
`fix/r4-core`.  Report base/HEAD, files, commands + pass/fail, finding evidence
with before/after, and the exact commit-guard/I/O-tracking interface QA must
use.  Do not claim a finding closed without a regression that fails on the
base.
