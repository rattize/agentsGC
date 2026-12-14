# Runtime operations (GPU ownership, worker unit, NVML)

This directory owns the operator-facing side of `studio/runtime/`.  The runtime
specification is [docs/GPU_LIFECYCLE.md](../../docs/GPU_LIFECYCLE.md); the
acceptance test A16 is defined in [docs/ACCEPTANCE_TESTS.md](../../docs/ACCEPTANCE_TESTS.md).

The implementation in `studio/runtime/` is exercised by the standard suite with
a fake clock, fake NVML observer, fake managed unit and fake adapter.  **No part
of this document has been executed on real hardware.**  The real paths
(`nvidia-smi`, `systemctl`) are written but only covered by argument-level unit
tests; A16 is the gate that proves them on the target host.

## 1. Install

1. Install the worker environment outside the Core virtualenv, under a dedicated
   user (`creation`) and a read-only model cache.  Core must not import PyTorch
   or the inference SDK (enforced by `tests/core/test_import_boundary.py`).
2. Install the unit from `ops/runtime/creation-gpu-worker.service`.  Keep the
   file root-owned and not writable by `creation`; the allowlist is the file
   itself.
3. Set the unit name, scope and device UUID in the managed configuration:

   ```yaml
   runtime:
     mode: nvml
     device_uuid: GPU-00000000-0000-0000-0000-000000000000
     lock_path: /run/creation-studio/gpu.lock
     unit: creation-gpu-worker.service
     unit_scope: user          # or "system" when the unit is system-wide
     idle_seconds: 60
     thermal_limit_c: 80
     thermal_release_c: 75
     stop_grace_seconds: 15
     recovery_grace_seconds: 10
     warm_vram_headroom_mib: 1024
     sample_interval_seconds: 2
   ```

   `mode: nvml` without `unit` is rejected at startup: a physical GPU that
   cannot be stopped through a managed unit must not be kept warm.
4. `known_units:` (list) may name additional operator-registered units.  Every
   listed unit is stopped and verified during `Runtime.start()`.

`systemctl --user` needs a reachable user manager.  For a service that runs
without a login session, either use `unit_scope: system` with a narrowly
scoped polkit rule for `creation`, or enable lingering for the user.  Do not
grant the Studio process root.

## 2. Lock path permissions

* One path for every profile (`mock`, `fake-api`, `managed`): the lock protects
  the physical GPU, not a profile.
* The parent directory must be writable by the Studio service user only
  (`/run/creation-studio`, mode `0750`, owner `creation`).  The file is created
  `0600` and locked with `flock(LOCK_EX | LOCK_NB)` for the lifetime of the
  process.
* A second Core is refused with `CONFLICT: GPU is owned by another process`.
  The kernel releases the lock when the process dies, so a crash never leaves a
  stale lock.
* Keep the lock file out of backups and off network filesystems (`flock` is not
  reliable over NFS).
* Fake profiles default to a per-process lock file in the temporary directory so
  parallel test runs in separate worktrees cannot collide.  Production must set
  `lock_path` explicitly.

## 3. NVML sampling

`NvidiaSmiObserver` runs two fixed-argv commands with a 2 s timeout:

```sh
nvidia-smi --query-gpu=uuid,memory.total,memory.free,temperature.gpu \
  --format=csv,noheader,nounits
nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv,noheader,nounits
```

* Rows are filtered by `device_uuid`; an unparsable row, a non-zero exit, a
  timeout or a missing binary yields "no sample".
* Three consecutive failures, or a sample older than 6 s, set the state to
  `OFFLINE`.  CPU lanes keep working; GPU admission returns `gpu_offline`.
* `status()` samples on demand (it is a read-through, not a cached value), so a
  failing `nvidia-smi` is visible immediately.
* Admission re-samples.  New load needs `free_mib >= peak + 1024`; warm reuse
  needs `free_mib >= max(0, peak - resident_mib) + 1024`.  When the resident
  amount cannot be attributed the full peak is required.
* Any compute PID that is not inside the managed unit's cgroup counts as
  external (`gpu_external`).  Graphics memory is already part of `free_mib`.
* NVML is a snapshot: a process may grab the GPU immediately after admission.
  The Runtime records external activity and never signals an external PID.

`nvidia-smi` is not available inside the standard test suite; the observer is
covered by parsing tests with a patched `subprocess.run`.

## 4. Stop escalation timings

| Step | Budget | Implementation |
|---|---|---|
| Adapter cooperative cancel | 10 s | `adapter.cancel(fence)` wrapped in `asyncio.wait_for` (`cancel_grace_seconds`) |
| Unit stop | 15 s | `systemctl stop <unit>` with `TimeoutStopSec=15`; TERM, then KILL by the unit's own timer |
| Forced control-group kill | 10 s | `systemctl kill --signal=SIGKILL <unit>` if `stop` times out or fails |
| Reclaim verification | 10 s | `recovery_grace_seconds`, polled every 20 ms |
| Job deadline | `timeout_seconds` | measured from the PREPARING commit on the monotonic clock |

Verification requires **all** of:

1. `systemctl is-active <unit>` is not `active`;
2. the unit's `cgroup.procs` is empty;
3. no compute PID observed for the worker's cgroup remains in NVML.

If verification fails, the state becomes `QUARANTINED`, the failed job raises
`CLEANUP_UNVERIFIED`, and no GPU work may start.  `torch.cuda.empty_cache()` is
never used as evidence of reclamation.

## 5. Quarantine recovery

`QUARANTINED` means Studio cannot prove the previous worker released the GPU
(leftover cgroup, unreadable unit state, or a surviving compute context).

1. Do **not** delete the lock file; it does not block recovery.
2. Inspect the unit and the device:

   ```sh
   systemctl --user status creation-gpu-worker.service
   systemctl --user show --property=ControlGroup --value creation-gpu-worker.service
   cat /sys/fs/cgroup/<ControlGroup>/cgroup.procs
   nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv,noheader,nounits
   ```

3. Stop the unit and confirm it is inactive with an empty cgroup.  If a process
   survives, kill the unit's cgroup (`systemctl kill --signal=SIGKILL`), never a
   bare PID: the PID may already belong to something else.
4. Record `free_mib`, `temperature_c` and the cgroup contents before and after.
5. Restart Core.  `Runtime.start()` stops and verifies every known unit again;
   only then does the state return to `IDLE`/`BLOCKED_*`.
6. If the GPU is still unreclaimable, leave Studio in `QUARANTINED`: CPU lanes,
   asset access and status endpoints keep working.

## 6. A16 measurement checklist (not executed here)

Run on the operator-approved host with the dedicated unit and the existing model
cache.  Record every value; do not claim GPU behaviour from the fake suite.

- [ ] `nvidia-smi` version, driver version, GPU UUID, total MiB.
- [ ] Unit name, `KillMode`, `Restart`, `TimeoutStopSec`, `CUDA_VISIBLE_DEVICES`.
- [ ] Cold load of a short WAV job: `LOADING` then `RUNNING`, temperature, free
      MiB before load, peak free-MiB drop, wall time.
- [ ] Warm reuse with the same `reuse_key`: `adapter.load` not repeated, free MiB
      and temperature before/after.
- [ ] Idle unload: with no follow-up job, wait `idle_seconds`; confirm unit
      inactive, cgroup empty, managed CUDA context gone from `nvidia-smi`, free
      MiB recovered (before/after values).
- [ ] Cancel during load and during inference: unit stops, cgroup empty, no
      compute context, job ends `CANCELLED`.
- [ ] Injected failure (worker crash / OOM / timeout): no next unit start before
      the previous worker is verified reclaimed; record the event order.
- [ ] `reuse_key` switch between two managed profiles that share the cache:
      record the order of "old unit inactive + cgroup empty" before "new load".
- [ ] External LLM or desktop process holding the GPU: Studio waits
      (`gpu_external`), the external process is not signalled, and admission is
      re-evaluated after it exits.
- [ ] Existing standalone service still healthy (`GET /health`), unchanged.
- [ ] Measured VRAM ceiling and the safety margin chosen for each GPU profile.
- [ ] Lock: a second Core is refused with `CONFLICT`; the first Core's lock is
      released on `close()`.
- [ ] No new model weights downloaded during the run.
