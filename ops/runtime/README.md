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
3. Bind **every enabled GPU backend** to its own unit, device UUID and loopback
   endpoint.  A profile switch (mock → Stable Audio) starts and stops the unit of
   the plan's `backend_id` only; an unrelated unit is never touched.

   ```yaml
   runtime:
     mode: nvml
     device_uuid: GPU-00000000-0000-0000-0000-000000000000  # host default
     lock_path: /run/creation-studio/gpu.lock
     unit_scope: user          # or "system" when the units are system-wide
     external_compute_policy: strict  # default; shared is explicit opt-in
     idle_seconds: 60
     thermal_limit_c: 80
     thermal_release_c: 75
     stop_grace_seconds: 15
     recovery_grace_seconds: 10
     warm_vram_headroom_mib: 1024
     sample_interval_seconds: 2
     # backend_id -> the one managed unit allowed to serve it
     units:
       mock: creation-gpu-worker.service
       stable-audio: creation-stable-audio.service
     # per-backend identity; endpoint is a fixed loopback URL with a port
     backends:
       mock:
         device_uuid: GPU-00000000-0000-0000-0000-000000000000
         endpoint: http://127.0.0.1:8769
       stable-audio:
         device_uuid: GPU-00000000-0000-0000-0000-000000000000
         endpoint: http://127.0.0.1:8321
   ```

   `Runtime.start()` refuses an ambiguous configuration (Core then keeps CPU
   work in degraded mode) when:

   * a registered backend (including a disabled one that stays visible) has no
     binding — bind it, or mark it `lane: cpu`/`remote`;
   * two GPU backends share one unit;
   * a binding names a service that is not in `units`/`known_units`/`unit`;
   * a GPU binding has no device UUID (`mode: nvml`);
   * an `endpoint` is not `http(s)://127.0.0.1|localhost|[::1]:<port>`.

   `lane: cpu` (or `remote`) marks a backend that never owns the GPU; it needs no
   unit, and a `gpu` plan for it is refused instead of being routed somewhere.

   `mode: nvml` without any unit is rejected at startup: a physical GPU that
   cannot be stopped through a managed unit must not be kept warm.

   A single-adapter, single-unit profile (the bundled `mock`) needs no explicit
   map: the only unit is bound to the only backend.  With two adapters, the
   explicit `units` map is required — there is no "primary unit" fallback.
4. `known_units:` (list) may name additional operator-registered units, and
   `unit:` still declares one unit for a single-backend profile.  Every listed
   unit is stopped and verified during `Runtime.start()`.
5. `external_compute_policy` selects how independently managed GPU contexts
   affect Studio.  `strict` (default) preserves the existing behaviour:
   `gpu_external` / `BLOCKED_EXTERNAL` while any external compute context is
   observed, and no warm keep under external contexts.  `shared` is an explicit
   opt-in for a shared desktop: external contexts remain in
   `external_compute_count` telemetry but do not by themselves block admission
   or evict a resident Studio worker.  Shared still requires fresh complete
   evidence, the thermal hysteresis and `free_mib >= peak + headroom` for both
   cold load and warm reuse, and re-applies the decision immediately before
   execute (a post-admit external allocation withdraws with `gpu_memory`).
   Shared never signals or manages external processes and does not guarantee
   exclusive hardware access; a later external allocation can cause OOM and is
   handled only by recovering Studio's dedicated unit.  Invalid values fail
   startup before any lock, unit or adapter action.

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
* A successful GPU query whose compute list **or** temperature is unknown
  (`[N/A]`, a failed `--query-compute-apps`, a parse failure) is *unknown*
  evidence, not "no compute" and not "cool".  It sets `OFFLINE` with
  `GPU compute state is unavailable` / `GPU temperature is unavailable` and
  blocks GPU admission (`gpu_offline`).  A host whose driver cannot report the
  temperature must not run GPU jobs until the observer is repaired.
* `status()` samples on demand (it is a read-through, not a cached value), so a
  failing `nvidia-smi` is visible immediately.
* Admission re-samples.  Under `strict`, new load needs
  `free_mib >= peak + 1024`; warm reuse needs
  `free_mib >= max(0, peak - resident_mib) + 1024`, with full peak required when
  the resident amount cannot be attributed.  Under `shared`, both cold and warm
  admission need `free_mib >= peak + warm_vram_headroom_mib` (the full measured
  peak plus configurable safety margin, not a resident delta).
* Any compute PID that is not inside the managed unit's cgroup counts as
  external telemetry (`external_compute_count`).  In `strict` it also yields
  `gpu_external` / `BLOCKED_EXTERNAL`; in `shared` it does not block admission or
  warm keep by itself.  Graphics memory is already part of `free_mib`.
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
| Reclaim verification | 10 s | `recovery_grace_seconds`, polled every 100 ms |
| Job deadline | `timeout_seconds` | measured from the PREPARING commit on the monotonic clock |

Verification requires **all** of:

1. `systemctl is-active <unit>` answers exactly `inactive` (or `failed`);
   `deactivating`, `unknown`, an empty answer or a failed command is unknown;
2. the unit's `cgroup.procs` — and every nested `cgroup.procs` below it — is
   empty and readable (a failed `systemctl show` is unknown, not empty);
3. a fresh successful NVML sample with a *known* compute list shows no PID that
   belongs to the worker's cgroup.

If verification fails, the state becomes `QUARANTINED`, the failed job raises
`CLEANUP_UNVERIFIED`, and no GPU work may start.  `torch.cuda.empty_cache()` is
never used as evidence of reclamation.

Ownership is taken **before** `systemctl start` and released only by a verified
stop.  If the start raises, hangs, is cancelled or loses its acknowledgement,
the Runtime keeps the worker reference, stops and verifies the unit, and refuses
the next GPU start until the reclaim is verified.  Start and stop calls for one
unit are serialised: a stop requested during a start waits for the start call to
return and then stops and verifies (there is no fire-and-forget thread).
`Runtime.close()` stops a partially started unit.

CPU and remote tasks are in-process coroutines, so they cannot be reclaimed by a
unit stop.  A cancellation or deadline that is ignored after the bounded wait is
reported as `CLEANUP_UNVERIFIED`; a cooperative stop stays `CANCELLED`/`TIMEOUT`.

## 4a. Idle deadline and the commit confirmation

The idle deadline belongs to the same ownership boundary as admission: `admit`
re-checks it (and the `reuse_key`) even if the monitor tick has not run yet, and
a stale or mismatched warm worker is stopped, verified and re-sampled *before*
the memory decision.  The old worker's resident estimate is never reused for a
different key.

The frozen `Runtime` protocol has no `confirm_commit`, so the deadline is
confirmed with a **second** `finish(fence, keep_warm=True)` for the same fence:

| Call | Effect |
|---|---|
| `finish(fence, keep_warm=True)` (first) | keeps the worker warm and sets a tentative deadline |
| `finish(fence, keep_warm=True)` (second) | the success commit happened: refreshes the deadline **once** |
| further `finish(fence, keep_warm=True)` | idempotent, never extends the deadline |
| `finish(fence, keep_warm=False)` | overrides any tentative keep and stops the worker |

Core must call the second `finish` after its success commit.  Without it the
tentative deadline (measured from the first `finish`) applies.

## 5. Quarantine recovery

`QUARANTINED` means Studio cannot prove the previous worker released the GPU
(leftover cgroup, unreadable unit state, or a surviving compute context).

1. Do **not** delete the lock file; it does not block recovery.
2. Inspect the unit bound to the failed backend and the device:

   ```sh
   systemctl --user status creation-gpu-worker.service
   systemctl --user show --property=ControlGroup --value creation-gpu-worker.service
   cat /sys/fs/cgroup/<ControlGroup>/cgroup.procs
   find /sys/fs/cgroup/<ControlGroup> -name cgroup.procs -exec cat {} +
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
- [ ] External LLM or desktop process holding the GPU: under `strict` Studio
      waits (`gpu_external`) and re-evaluates after it exits; under explicit
      `shared` the same observation is telemetry, admission uses fresh evidence
      and `peak + headroom`, and the external process is never signalled or
      modified.
- [ ] Existing standalone service still healthy (`GET /health`), unchanged.
- [ ] Measured VRAM ceiling and the safety margin chosen for each GPU profile.
- [ ] Lock: a second Core is refused with `CONFLICT`; the first Core's lock is
      released on `close()`.
- [ ] No new model weights downloaded during the run.
