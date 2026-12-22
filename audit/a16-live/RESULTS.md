> Historical partial record (implementation `678eb24`). The completed A16
> acceptance under the approved shared policy is recorded in
> [`SHARED_POLICY_ACCEPTANCE.md`](SHARED_POLICY_ACCEPTANCE.md) and
> [`shared_policy_acceptance_2026-12-22.json`](shared_policy_acceptance_2026-12-22.json).

# A16 physical GPU acceptance — partial result, 2026-12-22

Implementation under review: 678eb24; starting HEAD: 063c02a.
RTX 3090, 24,576 MiB, existing external compute workloads preserved.
These are opt-in diagnostics, outside the standard offline test suite.

## Physical observation and admission

Run from the repository root:

```bash
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B audit/a16-live/verify_external_admission.py
```

The real NvidiaSmiObserver and RuntimeService ran in NVML mode with a
temporary lock and an injected fake unit/adapter. No real service was
controlled in this first diagnostic.

- GPU reported 22,352 MiB free, 30 C, 7 external compute processes.
- Runtime status: BLOCKED_EXTERNAL, simulated=false.
- GPU admission returned gpu_external; execute independently withdrew
  admission, with zero unit starts/stops after startup and zero adapter loads/runs.
- CPU-lane execution through the fake adapter completed.
- A second Runtime using the same temporary host lock returned CONFLICT.
- Before/after compute counts were 7/7; all initially observed contexts remained.

## Real systemd and CUDA reclaim

Run from the repository root:

```bash
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B audit/a16-live/verify_managed_reclaim.py
```

The diagnostic created one uniquely named temporary user-systemd unit with
KillMode=control-group, Restart=no, a 60-second maximum runtime, and a small
CUDA allocation in a separate process using the existing read-only ComfyUI
Python environment. The unit also started a sleep child. The production
RuntimeService and SystemdUnitController reclaimed this unit on startup.
The test intentionally provisioned the unit independently to test startup
reclaim while foreign compute prevented new GPU admission.

| Measurement | Result |
|---|---|
| Unit cgroup while running | 2 processes |
| Attributed NVML compute contexts | 1 |
| Free VRAM before | 22,353 MiB |
| Free VRAM with unit active | 22,033 MiB |
| Free VRAM after reclaim | 22,353 MiB |
| Unit stopped, cgroup empty | PASS |
| Attributed context absent from NVML | PASS |
| Prior external contexts preserved | PASS |
| Runtime after reclaim | BLOCKED_EXTERNAL |
| Subsequent GPU admission | gpu_external |
| Temporary unit removed | PASS |

No existing service was stopped or restarted. The user-systemd manager
reported degraded, but the dedicated unit lifecycle succeeded. Neither
diagnostic changed production code/configuration, exposed an endpoint,
or used external credentials.

## Related regression gate

- `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/runtime` — 214 passed,
  one Starlette deprecation warning, 7.95 s.
- `.venv/bin/python contracts/validate.py` — OK.
- `uvx --offline ruff check --select F821 audit/a16-live` — OK.

## Remaining A16 work

A16 remains PARTIAL. The real observation, external-process protection,
systemd startup reclaim, cgroup attribution and CUDA-context disappearance
were demonstrated. Actual managed model generation, warm reuse, runtime
idle unload, cancellation during inference, failure recovery, and
model-to-model switching remain unverified on hardware. The current host
has external compute contexts, and the documented admission policy
correctly blocks GPU work in this condition. Those workloads need to
release their contexts through normal operator-controlled operation before
the remaining admission-dependent tests can run. The existing Stable
Sound service was not queried or changed. The isolated temporary host
lock does not establish ownership of the production host lock path.
