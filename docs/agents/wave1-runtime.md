# Wave 1 — Runtime implementation brief

You are the Runtime implementation agent for Creation Studio.  Work **only**
inside the git worktree assigned to you (absolute path is given in your task
message).  Never read from or write to any other worktree, and never modify
`contracts/`, `docs/`, `prompts/` or another role's directories.

Read first: `AGENTS.md`, `prompts/agent-runtime.md`, `docs/MVP_SCOPE.md`,
`docs/ARCHITECTURE.md`, `docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`,
`docs/GPU_LIFECYCLE.md`, `docs/JOB_LIFECYCLE.md`, `docs/BACKEND_SPEC.md`,
`docs/ACCEPTANCE_TESTS.md`, `contracts/interfaces/*`, `docs/PROGRESS.md`,
`docs/DECISIONS.md`.

## Ownership

Editable: `studio/runtime/`, `ops/runtime/`, `tests/runtime/`.

Forbidden: `studio/core/`, `studio/api/`, `studio/storage/`, `studio/backends/`,
`studio/app.py`, `migrations/`, `config/`, `web/`, `mcp/`, `tests/core/`,
`tests/integration/`, `contracts/`, `docs/`, root `pyproject.toml`/`uv.lock`.

Wave 0 left `studio/runtime/__init__.py` as a stub with
`build_runtime(settings: Mapping[str, object], adapters: Mapping[str, Adapter])
-> Runtime`.  Replace it with the real implementation while keeping that exact
signature and the `studio.contracts.runtime` types (`Plan`, `Progress`, `Emit`,
`ArtifactCandidate`, `Result`, `RuntimeFault`, `Runtime`).

Do not add dependencies.  `pynvml`/`torch` are not available: the real NVML
path must use a fixed-argv `nvidia-smi --query-gpu=... --format=csv,noheader,nounits`
subprocess, and the systemd path a fixed-argv `systemctl` subprocess.  Neither
runs in the standard test suite.

You may import `studio.core.clock.{Clock,SystemClock,FakeClock}` (tiny shared
utility, already present in wave 0).  Never import `studio.core.container`,
`studio.core.jobs` or any Core state.

## Deliverables

### `studio/runtime/`

Suggested modules: `state.py`, `lock.py`, `nvml.py`, `units.py`, `fences.py`,
`runtime.py`, `fake.py`, `config.py`, `__init__.py`.

1. **Configuration** (`settings` mapping from `runtime:` in YAML):
   - `mode`: `"fake"` (default) or `"nvml"`.
   - `device_uuid`, `lock_path`, `unit` (managed unit name), `idle_seconds`
     (default 60), `thermal_limit_c` (80), `thermal_release_c` (75),
     `stop_grace_seconds` (15), `recovery_grace_seconds` (10),
     `warm_vram_headroom_mib` (1024), `sample_interval_seconds` (2).
   - fake mode also accepts `total_mib`, `free_mib`, `temperature_c`.
   - Unknown keys are ignored; invalid types raise `RuntimeFault("INTERNAL",
     "Runtime configuration is invalid")` from `start()` (not from the factory).

2. **Host lock** (`lock.py`): exclusive non-blocking `fcntl.flock` on
   `lock_path`, held for the lifetime of the process.  A second Core must be
   refused with `RuntimeFault("CONFLICT", "GPU is owned by another process")`.
   Release on `close()`.  All profiles use the same lock path.

3. **NVML observation** (`nvml.py`): protocol `GpuObserver` with
   `sample() -> Sample | None` (`total_mib`, `free_mib`, `temperature_c`,
   `compute_pids`, `graphics_pids`).  Implement `FakeGpuObserver` (settable
   values, injectable missing samples/failures, tracks every call) and
   `NvidiaSmiObserver` (fixed argv, 2 s timeout, parse errors → `None`).
   Three consecutive failures or a sample older than 6 s → `OFFLINE`; while a
   worker is being reclaimed → `QUARANTINED`.

4. **Managed units** (`units.py`): protocol `UnitController` with
   `start()`, `stop(grace_seconds)`, `is_active()`, `cgroup_pids()`,
   `main_pid()`.  `FakeUnitController` for tests (records calls, can simulate
   stop failure, leftover cgroup, PIDs).  `SystemdUnitController` uses
   `systemctl --user`/system `systemctl` with fixed argv and
   `KillMode=control-group` semantics documented in `ops/runtime/`.  Never
   signal an external PID directly.

5. **Fence registry** (`fences.py`): per-fence state machine with
   `cancel_requested`, `phase`, `worker_generation`, `deadline`, `reuse_key`.
   All transitions for one fence are serialised with an `asyncio.Lock`.
   `cancel(fence)` is idempotent, works before `execute` starts, and never
   affects another fence.  Stale-fence cancel is a no-op.

6. **Runtime** (`runtime.py`) implementing the protocol:
   - `start()`: acquire lock; stop/verify every known managed unit; reconcile
     GPU state (IDLE/OFFLINE/QUARANTINED); start the idle monitor.  Never
     touch an unmanaged/external PID.
   - `status()`: return a document matching `contracts/schemas/types.json#Gpu`
     (`state`, `simulated`, `device_uuid`, `total_mib`, `free_mib`,
     `temperature_c`, `external_compute_count`, `observed_at`,
     `active_job_id`, `reason`).
   - `admit(plan)`: for `lane != "gpu"` return `None`.  For GPU: serialise with
     the idle-stop path; re-sample; return `gpu_quarantined`, `gpu_offline`,
     `gpu_external`, `gpu_thermal`, or `gpu_memory` in that precedence, else
     `None`.  New load requires `free >= peak + headroom`; warm reuse requires
     `free >= max(0, peak - resident_mib) + headroom`.  Thermal release needs
     two consecutive samples `<= thermal_release_c`.
   - `execute(plan, emit)`: serialise per fence.  If cancellation was
     requested before start → raise `RuntimeFault("CANCELLED", ...)` without
     loading.  Emit `LOADING` only when a cold load is required (different
     `reuse_key` or no warm worker), then `RUNNING`; delegate to
     `adapter.load(plan)` once per `reuse_key` and `adapter.run(plan, emit)`
     once per job.  Enforce `plan.timeout_seconds` from the PREPARING commit
     with a monotonic deadline.  On timeout, adapter exception, OOM
     (`MemoryError` or adapter `RuntimeFault("GPU_OOM")`), crash or
     cancellation: mark the worker unusable (`keep_warm` impossible), stop and
     verify the managed unit, then raise the mapped `RuntimeFault`.  If the
     stop cannot be verified → `RuntimeFault("CLEANUP_UNVERIFIED", ...)` and
     `QUARANTINED`.
   - `cancel(fence)`: set intent, call `adapter.cancel(fence)` (best effort,
     max 10 s), then stop the managed unit and verify (`unit inactive`,
     `cgroup_pids()` empty, no attributed compute context).  Idempotent.
   - `finish(fence, keep_warm)`: serialise.  `keep_warm=True` on success keeps
     `RESIDENT_IDLE` with an idle deadline on the monotonic clock and records
     the fence's reuse key; `keep_warm=False` overrides a tentative warm keep
     and performs DRAINING → stop/verify → IDLE/blocked state.  Never start
     the next job before the previous worker is verified reclaimed.
   - Idle monitor: runs even with an empty queue; on the first tick after the
     deadline it starts DRAINING.  CPU jobs and `status()` calls must not
     extend the deadline.  A new admission with the same `reuse_key` just
     before the deadline must not be stopped by the stale timer (generation
     counter).  Different `reuse_key` waits for the old worker's verified
     reclaim.
   - `close()`: stop the monitor, drain/stop the worker, verify, release the
     lock.  Best effort; never raise from `close()`.

7. **Failure policy**: OOM, worker crash, timeout, upstream unknown ID and
   cancellation are never kept warm.  `torch.cuda.empty_cache()` is irrelevant
   here: verification is unit-inactive + cgroup empty + compute context gone.
   Record transitions in an in-memory audit deque exposed through
   `status()`'s `reason` only as a short public string, never paths.

### `ops/runtime/`

- `creation-gpu-worker.service` example: immutable name/command allowlist,
  `KillMode=control-group`, `Restart=no`, `Environment=CUDA_VISIBLE_DEVICES=<uuid>`,
  dedicated loopback port, no root, no Docker socket.
- `README.md`: install, lock path permissions, NVML sampling, stop escalation
  timings, quarantine recovery procedure, A16 measurement checklist.

### `tests/runtime/` (offline, fake clock/NVML/unit/adapter)

Cover A04–A08 boundaries:

- **A04/A07**: GPU exclusivity is Core's dispatcher, but assert the Runtime
  serialises fences and that `admit` refuses: external compute, insufficient
  VRAM, thermal, missing samples, quarantined; CPU lane admits regardless;
  external PIDs are never signalled (assert `FakeUnitController` calls);
  thermal release after two samples; double-Core lock refusal.
- **A08**: same `reuse_key` loads once; idle stop after the deadline; CPU jobs
  and `status()` do not extend it; admission just before the deadline is not
  killed by the stale timer; different key waits for verified reclaim; OOM,
  crash, stop failure and timeout inject → no next start before reclaim;
  stop failure → QUARANTINED, then recovery after the fake unit reports clean
  and a new Runtime `start()` succeeds.
- **Cancel**: before execute, during LOADING, during RUNNING; idempotent;
  stale fence isolation.
- **Status**: document validates against the `Gpu` schema (load
  `contracts/schemas/types.json` from the repo root in the test).

Use only `asyncio`, `pytest`, `pytest-asyncio` (already installed) and the
standard library.  No sleeps longer than a few milliseconds; drive time with
`FakeClock` and explicit `advance()`/tick calls.  Expose a test seam
(`runtime.tick()` or an injectable monitor) so the idle loop is deterministic.

## Quality bar

- `uv sync --locked --extra test` then `uv run pytest tests/runtime -q` must
  pass, and `uv run pytest tests/core -q` must still pass (you changed only
  your own files, but the stub replacement must not break Core's boot tests).
- Document the real-hardware steps that were **not** executed (A16).
- Do not claim GPU behaviour was verified on hardware.

## Commit and report

Commit on your branch: `feat(runtime): GPU ownership, fences, idle unload and recovery`.

Report: base/HEAD SHA, changed paths, commands and results, test counts,
which A0x criteria are covered by which test, and every untested real-hardware
condition.
