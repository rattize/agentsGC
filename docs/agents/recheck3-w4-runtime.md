# Recheck 0d9a9ea — W4 runtime lane independence and progress (T05 runtime, T06 repository)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{JOB_LIFECYCLE,GPU_LIFECYCLE,ARCHITECTURE}.md`,
`audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-0d9a9ea/verify.py`, `docs/DECISIONS.md` and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/runtime/{runtime,fences}.py`, `studio/core/jobs.py`,
`tests/runtime/`, and new/owned progress tests under `tests/core/`
(`tests/core/test_progress.py`, `tests/core/test_job_transitions.py` if
needed). Do **not** edit `studio/core/dispatch.py`, `container.py`, `app.py`,
`assets.py`, `db.py`, `studio/storage/`, `studio/backends/`, `studio/api/`,
`web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.
W1 owns the dispatcher/container wiring.

## T05 runtime (P1) — CPU work never waits on a GPU stop

The audit holds a managed unit stop inside the executor; a CPU job stays
`QUEUED` for the 1.25 s hold and only runs after release. `RuntimeService`
takes `_gpu_lock` in `finish()` (and `cancel()`) for every fence, so CPU
completion is serialised behind GPU stop/observation.

- Add `lane` to `FenceState` and set it from `Plan.lane` in `execute`
  (`get_or_create(..., lane=plan.lane)`), with a safe default for older callers.
- `finish(fence)` and `cancel(fence)` must not take `_gpu_lock` for a non-GPU
  fence. A CPU finish/cancel only touches its own fence and adapter; GPU
  exclusivity, stop verification, quarantine, idle/reuse and ownership stay.
- A GPU stop or `status()` holding `_gpu_lock` must not prevent CPU
  `execute`, `finish` or `cancel`.

Regressions: hold the fake unit stop (or `_stop_worker`) while a CPU
execute/finish/cancel completes; assert no GPU lock wait and the GPU job does
not start again before the stop is confirmed. Keep all existing runtime tests.

## T06 jobs (P2) — per-fence progress limit and no retained marker

The audit: four normal progress events in one clock tick with different stages
are all written (revision +4); after success one `_progress_marks` entry
remains.

- Apply the 1 Hz normal-progress limit per `(job_id, fence)`, not per
  `(job_id, fence, stage)`. Genuine state transitions (LOADING/RUNNING) remain
  immediate and are not rate-limited. Keep the within-stage percent
  non-decreasing rule and the fence/state checks.
- Add a public `clear_progress_marks(job_id)` (or equivalent) and clear the
  marker on every terminal path (success, failure, timeout, cancel) and when a
  job is requeued or claimed under a new fence, so old fence markers cannot
  accumulate. W1 calls it after a successful publication.
- Old-fence events must still be rejected; repeated success/fail/cancel/
  requeue must not grow the map.

Regressions: fixed clock, same tick, four different stages → exactly one
accepted and revision +1; LOADING/RUNNING transitions immediate; after success
the map has no entry; repeated terminal/requeue cycles leave none and stale
fences are rejected. Keep existing progress tests (adapt only assertions that
encoded the defect).

## Verification

`uv run pytest tests/runtime tests/core -q` and `uv run pytest -q` must pass.
Commit on `fix/r3-runtime`. Report base/HEAD, files, commands + pass/fail,
per-finding evidence, and the exact `FenceState.lane` /
`clear_progress_marks` interface W1/W5 must use.
