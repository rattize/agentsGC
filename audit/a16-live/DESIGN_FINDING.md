# A16-D01 — External GPU context policy blocks ordinary desktop use

Severity: High (operational release blocker for this host).
Type: specification/design defect. Implementation conforms to the current policy.

## Evidence

On 2026-12-22 the RTX 3090 reported 24,576 MiB total, 22,266 MiB free,
32 C and seven external compute contexts. Observed consumers included
Sunshine, desktop integration, Nautilus, the desktop portal, resource
monitor, ComfyUI and a separate Python process. No attribution of the
separate Python process to a particular service was established.

The real Runtime reported BLOCKED_EXTERNAL and refused GPU admission and
execution with gpu_external. The physical admission and reclaim diagnostics
in this directory demonstrated that the external contexts were preserved.
Idle CUDA-context existence does not establish active inference load.

Root cause: docs/GPU_LIFECYCLE.md explicitly blocks admission for any
external compute context, and studio/runtime/runtime.py implements that
rule in _admission_block(), _state_now() and the resident-drain policy.
A07 and A16 in docs/ACCEPTANCE_TESTS.md encode the same assumption.
The rule will indefinitely prevent normal use on a shared desktop even
when ample VRAM is available.

## Proposed design change

Separate exclusive ownership among Studio-managed workloads from
coexistence with independently managed GPU workloads. Provide an explicit
operator-configurable admission policy:

- Strict: preserve the existing external-context blocking behavior.
- Shared: retain accurate reporting of all external compute contexts;
  admit a single Studio GPU job only with fresh complete GPU evidence,
  acceptable temperature and measured model peak plus configurable safety
  margin available. Keep the existing host lock, GPU slot, fence checks
  and managed-unit cleanup guarantees. External context appearance alone
  should not force eviction of the Studio resident worker under this mode.
  Reassess the current capacity, temperature and ownership evidence before
  reuse and start. Do not infer that a foreign context is idle solely
  from its memory footprint or a utilization snapshot.

Use the shared policy for this desktop after its measured acceptance passes.
Retain strict mode for an operator wanting external-context exclusion.
An external application can allocate memory after the admission snapshot;
shared mode does not guarantee exclusive hardware access. Handle resulting
OOM/failure by recovering Studio-owned work, without stopping external
workloads. If external-workload exclusion is required, it needs cooperative
scheduling or strict mode.

## Acceptance

- Identical seven-context observation with sufficient memory allows a
  qualified Studio GPU plan under shared policy, blocks under strict policy.
- Either policy denies missing/stale observations, insufficient VRAM,
  thermal limits, unqualified model profiles and quarantined workers.
- New GPU admission cannot bypass a held Studio slot/host lock; recheck
  conditions immediately before actual start or warm reuse.
- An external allocation between admission and execution that consumes
  required headroom withdraws admission before starting the unit.
- Existing resident reuse, cancellation, shutdown, crash, OOM, cleanup,
  timeout, storage ownership and all previous regressions remain intact.
- No PID-based termination, process-name allowlist, or implicit ownership
  transfer. Verify external contexts and process trees independently.
- Real desktop acceptance uses a dedicated unit and existing model cache,
  preserves the current external workloads, and records actual admission,
  small WAV generation, reuse, idle unload, cancellation, model switching,
  CUDA/cgroup disappearance and VRAM before/after.

The public wait reason and GPU state can retain their current enums. The
external count remains telemetry in both modes. Review public status
semantics and config schema before changing acceptance criteria; follow
docs/IMPLEMENTATION_PLAN.md for the specification change.
