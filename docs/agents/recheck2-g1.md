# Recheck 2f601bc — G1 Runtime/Core ownership (S02, S03, S04, S07)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{GPU_LIFECYCLE,BACKEND_SPEC,SECURITY,JOB_LIFECYCLE}.md`,
`audit/recheck-2f601bc/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-2f601bc/verify.py`, `docs/DECISIONS.md` D22–D28, and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/runtime/`, `studio/app.py`, `studio/core/container.py`,
`tests/runtime/`, `tests/core/test_binding_validation.py`,
`tests/core/test_startup_wiring.py`.
Do not edit `studio/core/{jobs,dispatch,registry,assets,media,db}.py`,
`studio/api/`, `studio/backends/`, `studio/storage/`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## S02 — rejected binding must make zero HTTP/unit operations

A non-loopback endpoint that matches in config and adapter is still rejected by
Runtime, but Core currently calls `refresh_availability()` after the failed
`Runtime.start`, producing authenticated health/models requests and leaving the
model `ready`.

- Core preflight must reject an endpoint that is not loopback
  (`127.0.0.1`/`localhost`/`::1`, with a port) before any HTTP client or unit
  action, in addition to unit/device/endpoint equality.
- If `Runtime.start()` fails for any reason, record the affected GPU backends
  in `invalid_backends` and do not probe their `health()`; keep CPU app service.
- `invalid_backends` must drive availability, submit and `/v1/backends` exactly
  as the existing mismatch path does.
- Regression: matching non-loopback config+adapter → degraded, zero unit
  start/stop/reclaim, zero HTTP requests (including `/v1/backends`), model
  unavailable/503, CPU `/v1/projects` and a mock CPU job still work.

## S03 — one GPU identity for lock, observation, binding and worker

Runtime currently builds the observer from the global `device_uuid` while a
backend binding may declare a different UUID; admission uses the observer of
the other GPU.

- Require the global runtime `device_uuid` and every GPU binding's
  `device_uuid` to be identical at startup (and Core preflight).  A missing
  global UUID with a bound GPU is an error.  A mismatch refuses start with zero
  unit start/stop and zero HTTP.
- The host lock, observer, admission, start and reclaim must all use the same
  identity.  Do not add multi-GPU support.
- Regression: global `GPU-observed` vs binding `GPU-bound` → start refused,
  zero starts/stops; a matching UUID still starts.

## S04 — pre-stop attribution must be fresh

`attribution_known` remains true after an earlier successful read.  If the
pre-stop cgroup read now fails and a new PID appears in the worker cgroup,
`_verify` treats the old PID list as complete and wrongly succeeds.

- Separate historical known PIDs from *current pre-stop completeness*.  Reset a
  per-stop freshness flag before the pre-stop observation; a failed or
  empty-while-active read makes the current stop incomplete even if older PIDs
  were known.
- `_verify` may succeed with no residual compute.  With residual compute it
  succeeds only when the current pre-stop observation was complete and the
  residual is disjoint from the union of known PIDs.  Otherwise
  `CLEANUP_UNVERIFIED`/`QUARANTINED`.
- Apply to normal finish/cancel, startup reclaim and multiple units.
- Regression: known 8101, then add 8102, fail the pre-stop read, leave 8102 in
  compute → quarantine; a clean empty sample after stop recovers on restart;
  known attribution + unrelated external compute still succeeds.

## S07 — missing sample before side effects is a requeue

When the fresh sample is missing/unknown immediately before a cold start or
warm reuse, `_execute_gpu` raises `RuntimeFault("INTERNAL")`; Core fails the
job.  It must raise `AdmissionWithdrawn("gpu_offline")` instead (no unit/load/
run side effects), so Core requeues and retries after recovery.  A persistent
outage reaches the existing GPU wait deadline (`RESOURCE_WAIT_EXPIRED`), not a
failure.

- Do not withdraw after an unreclaimed/quarantined worker; preserve the
  existing `CLEANUP_UNVERIFIED`/quarantine conditions.
- Regression: one missing sample → QUEUED; recovery → SUCCEEDED; persistent
  missing → RESOURCE_WAIT_EXPIRED; start/load/run remain 0 during the missing
  window.

## Core interface for G2

Add `Container.refresh_catalog()` (no HTTP): refresh the registry from the
adapters' current `describe()`, update `backend_health` from each adapter's
`last_health` when present, and re-apply availability with the existing
cold-start signal.  G2 will call it after a successful execution/load.  Keep
it side-effect free with respect to units and HTTP.

## Verification

`uv run pytest tests/runtime tests/core -q` and `uv run pytest -q` must pass.
Do not weaken prior tests.  Commit on `fix/g1-ownership`.  Report base/HEAD,
files, commands, pass/fail, finding evidence, and the exact
`refresh_catalog`/invalid-backend interface G2 must use.
