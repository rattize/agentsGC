# Remediation W2 — Runtime ownership, fail-closed evidence, unit binding

You are the Runtime remediation agent. Work only in the assigned worktree. Read
`audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-02, CS-03, CS-04,
CS-11, CS-17), `audit/REMEDIATION_PLAN.md` (W2), `audit/TEST_RESULTS.md`,
`docs/{GPU_LIFECYCLE,BACKEND_SPEC,JOB_LIFECYCLE}.md`.

Owned paths: `studio/runtime/`, `ops/runtime/`, `tests/runtime/`.

Forbidden: `studio/app.py`, `studio/core/`, `studio/api/`, `studio/storage/`,
`studio/backends/`, `config/`, `migrations/`, `web/`, `mcp/`, `tests/core/`,
`tests/integration/`, `contracts/`, `audit/`, `docs/`. Configuration keys and
caller changes must be reported to the lead; do not edit Core files.

## CS-02 — fail closed on unknown evidence (P0)

- Separate "successful empty observation" from "unknown". `sample is None`,
  compute-PID query failure, or unknown temperature must **not** admit GPU work
  and must **not** count as proof of cleanup.
- `admit`: unknown sample → `gpu_offline`; unknown temperature → block
  (`gpu_offline`); unknown external compute → block; only a fresh successful
  sample may return `None`.
- `finish`/`cancel`/`_verify`: require a fresh successful sample showing no
  attributed compute context, plus an explicit `inactive` unit and an empty
  **recursive** cgroup subtree. `unknown`, `deactivating`, failed unit command
  or failed cgroup query are not proof. After the grace window → 
  `CLEANUP_UNVERIFIED` and `QUARANTINED`.
- Implement recursive cgroup enumeration (walk children, not just direct
  entries) in the systemd controller; keep the fake controller injectable.
- Regression: total NVML failure, compute-only failure, temperature-only
  missing, unit command failure, `deactivating`, child cgroup residual,
  attributed context residual. Each must keep the next GPU start at 0, keep CPU
  work running, and recover after an explicit clean restart.

## CS-03 — track partially started units (P0)

- Track ownership from before `unit.start()` until verified stop. If start
  raises, times out, is cancelled or its acknowledgement is lost, keep the
  reference, attempt stop + verify, and refuse the next GPU start until
  verified. `close()` must stop a partially started unit.
- Serialize start/stop per unit; a stop requested during start waits for the
  start call to finish and then stops and verifies (no fire-and-forget thread).
- Regression with a controllable fake unit: start raises after activation,
  start hangs then completes after cancel, shutdown during start, delayed start
  completion after stop. Assert stop calls and that admission stays blocked
  until verified.

## CS-04 — backend/profile → dedicated unit binding (P0)

- Resolve the unit, device UUID and loopback endpoint from the plan's
  `backend_id` (runtime settings/backends config), not from a single primary
  unit. Support a mapping such as:
  `runtime.units: {mock: <unit>, stable-audio: <unit>}` and per-backend
  `runtime: {unit, device_uuid, endpoint}`.
- At `start`, validate: every enabled GPU backend has exactly one dedicated
  unit and device UUID; duplicates, missing bindings, shared/unknown services
  are rejected (start fails → Core degraded CPU mode). Never stop an
  unassigned unit.
- Regression: two fake units + two adapters; assert per-plan start/stop
  routing, profile switch, cancel/UNKNOWN cleanup on the correct unit, and no
  operation on the unrelated unit.

## CS-11 — idle/admission in one ownership boundary (P1)

- Check the warm worker's idle deadline inside `admit`/`execute`; if expired,
  stop + verify + re-sample before deciding. No reuse after the deadline even
  if the monitor tick has not run.
- Start the idle deadline after the success commit. Because the frozen contract
  has no `confirm_commit`, make a **second** `finish(fence, keep_warm=True)`
  refresh the deadline (idempotent confirmation); `keep_warm=False` still
  overrides. Document this in `ops/runtime/README.md`.
- Serialize idle stop, reclaim, admission and re-observation on the same GPU
  lock. A different `reuse_key` must reclaim and verify the old worker before
  the new load, and must not use the old resident estimate.
- Regression: deadline expiry before the next tick; admission before the
  deadline; slow commit then confirmation; different key with low free VRAM;
  cooling/external compute appearing at finish.

## CS-17 — isolated fixture worker (P1/P2)

- Add a test-only subprocess worker under `tests/runtime/` speaking
  newline-delimited JSON (`start/progress/result/error` with fence, 64 KiB
  line cap) and a supervisor used by tests that maps an unexpected child exit
  to `WORKER_CRASH`, verifies cleanup, and never signals unrelated PIDs.
- Keep production adapters in-process; this proves the process boundary and
  crash handling without changing the frozen Adapter protocol.
- Also distinguish confirmed stop from unverified termination for CPU/remote
  tasks: a non-cooperative task after the bounded wait must not be treated as
  cleanly stopped.
- Regression: child exits 1/segfault-like exit, child ignores SIGTERM then is
  killed within the bound, parent shutdown, orphan check, CPU parallel jobs
  unaffected, unrelated child PID untouched.

## Verification

`uv run pytest tests/runtime -q` and `uv run pytest tests/core -q` must pass.
Report any Core configuration keys the lead must add (unit map, device UUIDs,
endpoint) and any contract change you believe is unavoidable. Commit on
`fix/w2-runtime`. Report base/HEAD, files, commands, pass/fail, and unverified
hardware conditions.
