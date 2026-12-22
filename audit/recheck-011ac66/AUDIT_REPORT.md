# Independent recheck — 011ac66 (2026-12-22)

Starting HEAD f1a5075. Implementation 011ac66 and approved specification
c03a7af independently inspected. Public contracts and migrations unchanged.
All prior user files preserved, including the untracked verify.py.

## Verdict

A16-D01 is resolved. The approved strict/shared policy is implemented
consistently in Runtime configuration, state reporting, admission and
execute-time rechecks, warm finish and idle monitor. Shared mode conservatively
requires full measured peak plus headroom, including warm admission.
No new shared-policy release-blocking defect was demonstrated.

The previous full audio-based A16 evidence has matching committed hashes and
its driver and raw evidence were inspected. The evidence concerns a disposable
service copy with compatibility shims. It is not an independent rerun of that
audio generation test. The independent real physical lifecycle below used
a controlled adapter and actual CUDA allocation, NVML, systemd and cgroups.

A16-D02 remains a high-priority interoperability release blocker for the
unmodified native Stable Sound service, confirmed against live GET /health
and /openapi.json and the local source (90d1df2). See FINDINGS.md and
OPENCODE_FIX_PROMPT.md. Production integration remains conditional on
the approved compatible API, production configuration and native acceptance.
Physical OOM and genuinely distinct-model switch have not been verified.
The existing services were neither modified nor stopped.

## Independently executed gates

| Command (repository root unless indicated) | Result |
|---|---|
| UV_OFFLINE=1 .venv/bin/python -m pytest -q | 1040 passed, 4 browser opt-in skips, 2 warnings, 344.12 s |
| UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/runtime tests/integration/test_recheck20_shared_policy.py tests/core/test_config.py | 236 passed, 1 warning, 8.87 s |
| cd mcp; UV_OFFLINE=1 .venv/bin/python -m pytest -q | 123 passed, 5.33 s |
| cd web; npm run typecheck && npm run build && npm test | OK, 54 passed; Vite bundle-size warning |
| .venv/bin/python contracts/validate.py | OK |
| uvx --offline ruff check --select F821 studio tests audit/recheck-011ac66 | OK |
| git diff --check abc83fc..HEAD | OK |

Browser opt-in and full wheel gates were not independently repeated in this
turn; their passing results are recorded by the previous acceptance author.

## Independent hardware test

```bash
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B audit/recheck-011ac66/verify_shared_runtime.py
```

Observed:

- Seven external compute contexts, shared status IDLE, qualified cold job
  admitted and completed through the production Runtime.
- A second plan reused the same actual systemd worker PID; controlled adapter
  load called once.
- Idle deadline stopped the dedicated unit; cgroup empty, its real CUDA
  context disappeared, Runtime status IDLE.
- Cold restart for a third plan; cancelled controlled adapter run; Runtime
  returned CANCELLED and verified unit/cgroup/CUDA cleanup.
- All seven external contexts present afterward. Free VRAM before and after
  22,340 MiB. Temporary user unit removed and no matching unit remained.
- GPU workload was a bounded small torch allocation; the adapter was a
  fixture, not Stable Audio inference. This test independently supports the
  shared-policy lifecycle, with the previous detailed A16 evidence supplying
  the real model generation observations.

Evidence integrity: SHA-256 of verify_shared_desktop.py
8e7bbf74b301bb9020575a5db3e9ffd14dd071b7246c85c92b2401bbba3c5eb5
and shared_policy_acceptance_2026-12-22.json
99a09e3fe4173f4554204a74177250dca342ce79646de6a795105784931dbe05
matched the recorded report. Preserved earlier untracked verify.py SHA-256
dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24.
