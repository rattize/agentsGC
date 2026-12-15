# Recheck 0d9a9ea — W1 Core lifecycle and wiring (T01, T04/T05/T06 wiring)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ARCHITECTURE,JOB_LIFECYCLE,GPU_LIFECYCLE,ACCEPTANCE_TESTS}.md`,
`audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-0d9a9ea/verify.py`, `docs/REMEDIATION_PROGRESS.md` and
`docs/DECISIONS.md` D22–D38.

Owned paths: `studio/app.py`, `studio/core/{container,dispatch,assets,db,storelock}.py`,
`tests/core/` lifecycle/publication/dispatch tests, and
`tests/integration/test_process_lifecycle.py`. Do **not** edit
`studio/runtime/`, `studio/core/jobs.py`, `studio/storage/`,
`studio/backends/`, `studio/api/`, `web/`, `mcp/`, `contracts/`, `audit/`,
`docs/`, `config/`, `migrations/`. W4 owns `jobs.py`/`runtime.py`; W2 owns
`storage/`; W3 owns `backends/stable_audio/`.

## T01 (P0) — no store mutation after ownership release

Design agreed with the integrator:

- Add `StoreOwnership` + `StoreOwnershipLost` to `studio/core/storelock.py`.
  `activate()` after the flock is taken, `deactivate()` **before** it is
  released, `require()` raises `StoreOwnershipLost`.
- `Container` owns one `StoreOwnership`; `acquire_store()` activates it after
  `lock.acquire()`, `release_store()` deactivates then releases. Give it to
  `Database` (new optional `ownership=` keyword) and `ObjectStore` (settable
  `ownership` attribute).
- `Database.transaction()` calls `ownership.require()` before opening the
  connection and again in the guard immediately before `COMMIT` (so an old
  `to_thread` writer cannot commit after hand-off). Read-only `connect()` stays
  usable. Keep `CommitExpired`/busy-timeout semantics.
- `ObjectStore` requires ownership before any placement/rename/input copy/
  upload frame and before adapter staging writes (see W2's interface below).
  Cleanup/deletion stays allowed.
- Track in-flight filesystem I/O per staging fence in `ObjectStore` (or an
  equivalent tracker in `Dispatcher`): `cleanup_staging(fence)` must not delete
  a staging tree while a `collect`/`private_inputs` copy for that fence is
  still running; defer the cleanup until the I/O ends. `Dispatcher.close()`
  stops new scheduling, cancels tasks, awaits the task set, and waits (bounded
  by `cancel_grace_seconds`) for tracked filesystem I/O before the lifespan
  releases the store lock. A blocked DB publication must not hang shutdown: it
  is aborted by the ownership check when it resumes.
- Do not weaken SIGKILL recovery, cancellation, deadline or fence ordering.

Regressions (must fail on the base):

1. The audit barrier: block `assets.publish_success` in a thread, close the
   original ASGI lifespan, let a second Container acquire the real store lock
   (stop before recovery), release the thread; assert no job/asset row changed
   and no object file was added by the old writer.
2. A collection barrier: hold `objects.collect` (or the placement copy) in a
   thread, start graceful shutdown in a task, assert the store lock is still
   held until the I/O finishes, then release and assert the next owner can
   acquire and sees no half-written staging/object.
3. A claim/input-preparation barrier (`build_plan`/`private_inputs`): same
   ownership ordering; old writer leaves no durable change.
4. Keep the existing real-process SIGKILL and second-Core tests green.

## T04 wiring (P1) — publish the qualified capability on failure too

W3 adds `StableAudioAdapter.qualified` and only advertises the observed
`duration` maximum after a successful load. In `Dispatcher._execute_inner`,
call the registry-only `_publish_observed_capability()` in a `finally` around
the `runtime.execute` attempt, so a successful load followed by a failed
generate still publishes the observed maximum. Do not add HTTP, unit or
`/v1/backends` reads. Preserve the success path and the invalid-backend rules.
Regression with a fake adapter: load observes max 3, generate fails →
`GET /v1/models` max 3 and a 4 s submit is 422, no extra probe/start.

## T05 wiring (P1) — CPU lane independent of GPU stop/observation

W4 makes `RuntimeService.finish`/`cancel` avoid the GPU lock for non-GPU
fences and adds `FenceState.lane`. In `Dispatcher`:

- Schedule the CPU lane before any GPU-only wait.
- Move cancellation handling to per-job background tasks (deduplicated) and
  the GPU gate refresh + GPU lane scheduling to a background GPU tick, so a
  held GPU stop or slow `runtime.status()` never blocks CPU claim, execution,
  completion or cancellation. `drain()` awaits the execution, cancellation and
  GPU-tick tasks; `close()` cancels/awaits them.
- Keep the GPU exclusivity, quarantine-before-next-run and ownership rules.

Regression: hold a fake managed unit stop, submit two CPU jobs and a CPU
cancel; both CPU jobs complete and the cancel settles while the stop is held;
the GPU job does not start again before the stop is confirmed.

## T06 wiring (P2) — clear the progress marker on success

W4 makes the normal-progress limit per fence and exposes
`JobRepository.clear_progress_marks(job_id)`. Call it after a successful
`assets.publish_success` (and rely on W4 for failure/cancel/requeue) so a
completed fence leaves no marker. Regression: after success the internal map
has no entry for the job; repeated success/fail/cancel/requeue does not grow it.

## Verification

`uv run pytest tests/core tests/integration/test_process_lifecycle.py -q` and
`uv run pytest -q` must pass. Commit on `fix/r3-core`. Report base/HEAD, files,
commands + pass/fail, per-finding evidence, and any interface W5 must use.
