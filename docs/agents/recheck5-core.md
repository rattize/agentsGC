# Recheck 210ad7f — Core (V01, V04, V05, V07)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,JOB_LIFECYCLE,DATABASE_SPEC,SECURITY}.md`,
`prompts/agent-core.md`,
`audit/recheck-210ad7f/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-210ad7f/reproduce.py`.

Owned paths: `studio/api/assets.py`, `studio/app.py`, `studio/core/`,
`tests/core/`. Do not edit `studio/storage/`, `studio/backends/`,
`studio/runtime/`, `web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`,
`migrations/`.  A separate Native-worker package owns `studio/storage/` and
`studio/backends/paths.py`; Backends owns `studio/backends/stable_audio/`.

## V01 (High) — a cancelled import thread must finish before hand-off

`POST /v1/assets` runs `assets.import_asset_file` in `asyncio.to_thread`; the
dispatcher's `_FenceIO` does not track it.  The audit cancels the request after
the last ownership check, closes the old lifespan, lets a second Container take
the real flock, then resumes the thread: it creates an `objects/<xx>`
directory after hand-off (the final placement is rejected, but the directory
mutation remains).

- Move the store-I/O tracker to a shared composition-root object (for example
  `Container.store_io`, backed by a `studio/core/storeio.py` class equivalent to
  the existing `_FenceIO`) used by the dispatcher **and** the asset import
  endpoint.  Run the import through it instead of a bare `asyncio.to_thread`.
- `Dispatcher.close()`/the ASGI lifespan must wait for import writes and their
  temporary-file cleanup before the store lock is released, including when the
  request task was cancelled.  Keep the deferred staging cleanup semantics.
- Regressions: hold the import thread at the object-directory creation barrier,
  cancel the request, start shutdown, and assert a second Container gets
  `StoreLocked` while the thread is held; after release the old thread ends
  (no new object directory after hand-off) and only then does the next owner
  acquire.  Keep the existing publication/collection/preparation and SIGKILL
  hand-off tests green.

## V04 (High) — GPU recovery slot release must retry after SQLITE_BUSY

`_refresh_gpu_gate` clears `_gpu_quarantined` before releasing the held slots;
if `release_slot` raises `SQLITE_BUSY`, the next tick no longer enters the
recovery branch, so the slot stays occupied and the next GPU job stays QUEUED.

- Release every quarantined slot before clearing the quarantine flag and the
  pending set.  On a busy/locked error, keep the state pending, log sanitised
  `DB_BUSY`, and retry on the next tick; do not drop the job from
  `_quarantined_jobs`.
- Regression: real SQLite `BEGIN IMMEDIATE` during the first release; after
  release, 3 ticks free the slot and the next GPU job is admitted.  Keep the
  normal recovery path and quarantine semantics.

## V05 (Medium) — terminal/cancel DB waits must not stop the loop

`_expire` calls `begin_timeout`, `fail_timeout`/`finish_cancelled` and the
cancel path calls `finish_cancelled` synchronously; a 400 ms writer hold delays
a 20 ms loop callback by 437 ms.

- Run the wait-capable DB writes in the shared store-I/O tracker (worker
  thread), awaited by the dispatcher.  Keep the deadline/cancel ordering: a
  persisted cancel wins; a timeout settles `FAILED/TIMEOUT` with zero assets.
- Regression: hold `BEGIN IMMEDIATE` ~400 ms, call the real timeout path and a
  loopback GET; the 20 ms callback and the GET progress, then after release the
  job is TIMEOUT with zero assets.  Add a cancel-before-deadline case.

## V07 (Low) — normal progress after a writer wait

`record_progress` samples `clock.monotonic()` before opening the write
transaction.  If the writer lock is held, the sampled time is old; after release
two ordinary updates can be written within ~1 ms.

- Sample the monotonic time inside the write transaction, after the SQLite
  writer lock is held and under the existing marker lock, immediately before
  the 1 Hz decision/write.  Keep immediate state transitions, terminal cleanup
  and the marker serialisation from U05.
- Regression: fixed clock, hold the writer after the first clock sample,
  advance the clock 2 s, release and send two ordinary updates; only one is
  persisted (revision +1), while `PREPARING→LOADING→RUNNING` remains immediate.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass.  Run the
deadline and recovery cases repeatedly.  Commit on `fix/r5-core`.  Report
base/HEAD, files, commands + pass/fail, per-finding before/after evidence, and
the exact shared store-I/O interface QA must use.  Do not claim a finding
closed without a regression that fails on the base.
