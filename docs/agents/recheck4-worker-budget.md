# Recheck 2bac20c — Worker output budget (U02)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,BACKEND_SPEC,ASSET_SPEC,SECURITY}.md`,
`prompts/agent-backends.md`, `prompts/agent-runtime.md`,
`audit/recheck-2bac20c/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-2bac20c/reproduce.py` (the `worker_direct_output` case).

Owned paths: `studio/storage/staging.py`, `studio/storage/objects.py`,
`studio/backends/paths.py`, `studio/runtime/` only if a spawn hook is needed,
`tests/core/test_storage_capacity.py`, and a new
`tests/backends/test_native_worker_budget.py`. Do not edit
`studio/core/`, `studio/backends/{mock,stable_audio}/`, `studio/api/`, `web/`,
`mcp/`, `contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.  Core owns
`studio/core/` and the dispatcher wiring; Backends owns the Stable Audio
adapter.

## U02 (Medium) — direct native-child writes must stay inside the budget

The audit's fixture child receives `plan.staging` and writes a 101 B PNG
directly (not through `write_artifact`) into a store with cap 64 B.  Before
collection `usage()` is 101 B and `reserved_bytes` is 0; collection then fails
`DISK_FULL`.  The in-process `write_artifact` gate (D40) is correct but a
native child process bypasses it.

Implement a Core-owned **native worker spawn boundary** without changing the
frozen public API or the `Plan` dataclass:

- Add `async def spawn_worker(staging: Path, argv: Sequence[str], **kwargs)` to
  `studio/backends/paths.py`.  It looks up the staging gate registered by
  `ObjectStore.new_staging` (the same registry `write_artifact` uses).  With no
  gate (fake plans/unit tests) it delegates to `asyncio.create_subprocess_exec`
  unchanged.
- Extend the staging gate with a spawn operation.  At spawn, compute
  `quota = min(limits.max_job_bytes, store_bytes - reserve_bytes - usage() -
  reserved_bytes)`; if non-positive raise `StorageError("DISK_FULL")`.  Reserve
  the quota in the ledger and mark the native staging directory as
  **reserved** so `usage()` does not count its bytes while the child runs
  (`usage() + reserved_bytes` then accounts for the quota exactly once).  Spawn
  with `RLIMIT_FSIZE` soft/hard = quota (a `preexec_fn` or equivalent), a new
  session/process group, and a monitor that kills the process group if the
  staging tree grows past the quota.  The child may write directly to
  `plan.staging`; the helper is the supported native boundary.
- Return a small wrapper process object (`wait`, `communicate`, `returncode`,
  `pid`, `__getattr__`, async context manager) whose `wait`/`communicate`
  stops the monitor and settles the reservation: on exit remove the native
  reservation from the ledger and the exclusion set, so `usage()` then counts
  the real bytes.  If the child was killed or the tree exceeded the quota,
  raise `RuntimeFault("DISK_FULL", "The configured storage is full")` (the
  runtime maps it to `FAILED/DISK_FULL`).  On cancellation/exception always
  kill the process group, stop the monitor, release the reservation and leave
  no fragment.
- `cleanup_staging`/restart must also release any native reservation and clear
  the exclusion.  Keep the in-process `write_artifact` gate and S05/R06
  invariants exact; `usage() + reserved_bytes <= store_bytes - reserve_bytes`
  at every sample.

Regressions (fail on the base, pass after the fix):

1. The audit case: cap 64 B, reserve 1 B, a native child writes 101 B directly
   to `plan.staging` through `spawn_worker`; the job ends `FAILED/DISK_FULL`,
   zero assets, no staging/object fragment, and a sampler during the run never
   sees `usage()+reserved_bytes > 64`.  The child must not be allowed to leave
   101 B on disk.
2. Normal mock and Stable Audio (helper path) still pass the old T02 100 B
   regression and exact-fit success.
3. Native output + upload + private input + placement reservation in parallel
   stay within the budget; cancel, failure and restart reclaim the reservation
   and leave no temp/staging.
4. A child that writes multiple small files (each below the per-file limit)
   is killed/limited once the tree crosses the quota, with no published
   assets.

Document the supported native boundary in the module docstring and report the
exact `spawn_worker`/gate interface and the multi-file enforcement semantics
to the integrator (do not edit `docs/`).  Do not change the public or internal
contracts; if a `Plan` change turns out to be unavoidable, stop and report the
proposed change instead of editing `contracts/`.

## Verification

`uv run pytest tests/core/test_storage_capacity.py tests/backends -q` and
`uv run pytest -q` must pass.  Commit on `fix/r4-worker`.  Report base/HEAD,
files, commands + pass/fail, finding evidence with before/after, and any
residual limitation (for example a worker that bypasses `spawn_worker`).
