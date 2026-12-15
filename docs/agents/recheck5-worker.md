# Recheck 210ad7f — Native worker boundary (V02, V03)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,BACKEND_SPEC,ASSET_SPEC,SECURITY}.md`,
`prompts/agent-backends.md`, `prompts/agent-runtime.md`,
`audit/recheck-210ad7f/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-210ad7f/reproduce.py`.

Owned paths: `studio/storage/staging.py`, `studio/storage/objects.py`,
`studio/backends/paths.py`, `studio/runtime/` only if a worker hook is truly
needed, `tests/core/test_storage_capacity.py`, and
`tests/backends/test_native_worker_budget.py`.  Do not edit `studio/core/`,
`studio/backends/{mock,stable_audio}/`, `studio/api/`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## V02 (High) — the total output must be bounded, not per file

The current gate reserves the whole quota but relies on `RLIMIT_FSIZE` (per
file) plus a 20 ms tree monitor.  A child writing two 48 B files into a 64 B
store reaches 96 B on disk before the monitor kills it; the ledger says 64 B.

Implement a boundary that enforces the **aggregate** staging budget **before**
the bytes exist.  The supported design is a Core-owned streaming output:

- `spawn_worker` makes the child's `plan.staging` read-only for the child (the
  child may read inputs but cannot create files there).  It creates a
  Core-owned output directory (private, 0700) and passes the child a write
  pipe/descriptor (for example fd 3 via `pass_fds` + an env var) for framed
  artifact messages.  Core reads each frame and writes it through the existing
  staging gate/`write_artifact` path, which reserves the bytes before writing.
  A frame whose bytes would exceed the fence quota is rejected with
  `RuntimeFault("DISK_FULL")`; Core kills the process group and publishes
  nothing.
- If a simpler mechanism is available that strictly enforces the **total**
  physical bytes (not just per file) without changing public contracts, it may
  be used instead, but the audit's two-file case must never put 96 B on disk.
- Move accepted files into the staging tree only after the child has ended and
  the group is reaped; keep the ledger exact (`usage()+reserved_bytes <=
  store_bytes - reserve_bytes` at every sample, including the output dir).
- Document the native worker output protocol in the module docstring (do not
  edit `docs/`; report the protocol to the integrator).

Regressions: cap 64 B, a child sends two 48 B artifacts (or writes them
directly) → `FAILED/DISK_FULL`, zero assets, no staging/object fragment,
independent filesystem stat never exceeds 64, ledger never exceeds 64; a valid
79 B artifact + placement fits exactly in 158 B; concurrent upload/private
input/placement; cancel/restart reclaim.  A direct-write child that bypasses the
protocol must be denied before writing (read-only staging), not merely rejected
at collection.

## V03 (High) — descendants must be reaped before release

The audit's parent forks a child, exits 0; `wait()` returns 0, releases the
reservation, and removes staging; the descendant then recreates staging and
writes 48 B.

- Treat the spawned **process group/session** as the ownership unit.  After the
  leader exits, check for remaining group members; kill/reap them (SIGKILL to
  the group, bounded wait until `killpg(pgid, 0)` reports ESRCH) and only then
  move/remove the output, settle the reservation and restore the staging
  permissions.  `cleanup_staging`, cancellation and Core shutdown must do the
  same; never signal an unrelated process.
- Regression: parent forks a child that waits for a release file, parent exits
  0; `wait()` must not return until the descendant is gone, the reservation is
  settled, staging is removed, and releasing the file cannot recreate it.
  Repeat with cancel and Core shutdown; assert no unrelated PID is signalled.

## Verification

`uv run pytest tests/core/test_storage_capacity.py tests/backends -q` and
`uv run pytest -q` must pass.  Commit on `fix/r5-worker`.  Report base/HEAD,
files, commands + pass/fail, before/after evidence, the exact output protocol
and group-reaping interface, and residual limitations.  Do not claim V02/V03
closed without a regression that fails on the base.
