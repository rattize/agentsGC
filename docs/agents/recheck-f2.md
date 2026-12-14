# Recheck F2 — Runtime admission and stop attribution (R03, R04)

Work only in the assigned worktree. Read `AGENTS.md`, `docs/{GPU_LIFECYCLE,JOB_LIFECYCLE,BACKEND_SPEC}.md`,
`audit/recheck-58e1d50/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-58e1d50/verify.py`, `docs/REMEDIATION_PROGRESS.md`, and the
existing `studio/runtime/` and `tests/runtime/`.

Owned paths: `studio/runtime/`, `ops/runtime/`, `tests/runtime/`.
Do not edit `studio/app.py`, `studio/core/`, `studio/api/`, `studio/storage/`,
`studio/backends/`, `config/`, `contracts/`, `audit/`, `docs/`, other suites.

## R03 — re-evaluate the latest observations at execution admission

`admit()` correctly rejects low VRAM, high temperature and external compute,
but `execute()` only rechecks offline/evidence and then starts/reuses a worker.
Close the gap:

- Immediately before a cold unit start and immediately before warm reuse,
  re-read the observer and apply the same admission conditions as `admit`:
  quarantined, offline/unknown evidence, external compute, thermal block, and
  the VRAM fit (including the warm resident estimate and reuse key).
- Re-apply after stopping a stale/mismatched worker and re-observing.
- If the condition has collapsed, do not call `unit.start()`, `adapter.load()`
  or `adapter.run()`; return a public `RuntimeFault` (use `INTERNAL` with a
  sanitised message or an existing public code) so Core terminates safely.
  If a `RuntimeFault` with a wait-reason-like meaning is not in the frozen
  contract, do not invent a contract code; report the interface the Core owner
  can use to requeue.  Core will additionally call `admit()` immediately
  before `execute()`.
- The initial sample and the post-stop re-sample must be the *same* fresh
  sample used for the start decision, not an older `_last_sample`.

Regressions: change one condition at a time between `admit` and `execute`
(free VRAM, temperature, external compute, offline/unknown, quarantine) and
assert start/load/run are 0.  Also assert a normal start still works and the
warm-reuse path rechecks.  Keep all previous runtime tests green.

## R04 — retain pre-stop attribution evidence

`_stop_worker` swallows a failed pre-stop `cgroup_pids()` query.  If compute
context survives the stop, `_verify` compares it with an empty known set and
wrongly returns success.  Fix:

- Track attribution completeness per worker (for example
  `attribution_known` plus the union of observed PIDs).  A successful
  non-empty cgroup observation before stop marks attribution known; a failed
  or empty-while-active observation is not proof.
- `_verify` may succeed with no residual compute context.  If compute context
  remains, it may succeed only when pre-stop attribution is known and the
  residual PIDs are disjoint from the worker's attributed PIDs.  Otherwise
  return false → `CLEANUP_UNVERIFIED` and `QUARANTINED`.
- Apply the same rule to startup reclaim (`_reclaim_known_units`) and multiple
  managed units; never signal an unrelated PID.
- An explicit clean restart with an empty cgroup and empty compute context must
  clear the quarantine.

Regressions: pre-stop cgroup failure with surviving compute → quarantine, no
success; known attribution with an unrelated external compute PID → success
only when disjoint; empty compute after stop → success; clean restart
recovers; two units do not cross-attribute.  Use the existing fake units and
fake GPU observer.

## Verification

`uv run pytest tests/runtime tests/core -q` and `uv run pytest -q` must pass.
Do not weaken previous tests. Commit on `fix/r2-runtime` in logical commits.
Report base/HEAD, files, commands, pass/fail, finding evidence, and the exact
interface Core must use for a withdrawn admission.
