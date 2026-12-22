# A16 real desktop acceptance — shared external-compute policy

- **Date**: 2026-12-22
- **Result**: PASS for the conditions below
- **Implementation under test**: `011ac666df33d211d69fd0a86eac610a19ca6056`
  (branch `fix/recheck-ddfcf78`)
- **Approved specification/docs**: `c03a7af7a3fd528bea53d6d3ee3593ca2b6f9fd3`
- **Driver**: `audit/a16-live/verify_shared_desktop.py`
  (SHA-256 `8e7bbf74b301bb9020575a5db3e9ffd14dd071b7246c85c92b2401bbba3c5eb5`)
- **Sanitised raw evidence**: `audit/a16-live/shared_policy_acceptance_2026-12-22.json`
  (SHA-256 `99a09e3fe4173f4554204a74177250dca342ce79646de6a795105784931dbe05`)

This record is the completed A16 acceptance under the approved shared policy.
The earlier partial observation in `RESULTS.md` remains as its historical
record.  The offline software gate on `011ac66` passed before this hardware
run (standard pytest 1040 passed, 4 skipped; targeted regressions 145 passed;
MCP 123 passed; web tests 54 passed; browser smoke 4 passed; wheel built).

## Setup and safety

- GPU: RTX 3090, 24,576 MiB total, UUID
  `GPU-7b1ae4af-ad3c-dcc4-fca1-0255b8fc7ce0`.  Before the run NVML reported
  22,356 MiB free, 25 C and seven external compute contexts
  (`[6270, 8563, 8785, 46238, 145958, 400374, 404046]`).
- Existing local offline Stable Audio 3 Medium cache only, pinned revision
  `d4d3579395a8ac0df4ab13b5b1d7138ce7290f81`
  (`stabilityai/stable-audio-3-medium`).  No weights were downloaded and only
  the `medium` model was cached locally.
- Disposable data/config/service roots and uniquely named temporary user
  systemd units.  The existing Stable Sound service and ComfyUI were not
  modified or stopped; no signal was sent to any external PID.  Only the
  disposable registered units were started/stopped (and, for the injected
  failure case, the disposable unit itself was SIGKILLed).  Temporary units and
  unit files were removed and no `creation-a16-*` unit remained.

Command from the repository root (local paths supplied by the operator; the
sanitised evidence file is the copy committed above):

```bash
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B \
  audit/a16-live/verify_shared_desktop.py \
  --site-packages <copied-existing-runtime-site-packages> \
  --python <host-cpython-3.12-with-existing-cuda-runtime> \
  --idle-seconds 5 --peak-vram-mib 10240 --headroom-mib 1024 \
  --output <sanitised-evidence.json>
```

To make the unmodified existing Stable Sound service's API usable by the
Studio adapter during this disposable probe, the temporary service copy had
three local-only compatibility shims: `/health` publishes
`service_max_duration`, `POST /models/load` accepts the validated load request,
and `GET /artifacts/{id}/metadata` returns the adapter's `artifacts[]` metadata
shape with `sha256`.  The original service repository and running service were
not changed.  See **Remaining service API mismatch** below.

## Strict default observation

With the default `strict` policy and the same seven real external contexts,
the production `RuntimeService`/`NvidiaSmiObserver` reported
`BLOCKED_EXTERNAL`, `external_compute_count: 7`.  `admit` returned
`gpu_external`; `execute` independently withdrew admission with
`wait_reason=gpu_external`; no unit start/stop or adapter load/run occurred.

## Shared real lifecycle (real app, runtime and adapter)

`runtime.external_compute_policy: shared`; qualified profile
`peak_vram_mib=10240`, `warm_vram_headroom_mib=1024` -> admission threshold
`11264` MiB.

| Stage | Observation |
|---|---|
| Initial | API `GET /v1/gpu`: `IDLE`, 7 external contexts, 22,357 MiB free, 30 C; dedicated unit inactive. |
| Cold job | `SUCCEEDED`, one 1.0 s stereo 44.1 kHz PCM16 WAV (176,444 bytes, SHA-256 `630f12489b2b20e8368bd53e6ae131326e4238208083af44b2d4bade450e03f6`), 13.91 s end-to-end.  Service metrics: model load 10.63 s, load peak allocated 8909.48 MiB; inference 0.769 s, peak allocated 5115.48 MiB, reserved 9382 MiB.  Managed main PID 709442 in 22-process cgroup; NVML showed 7 external + 1 managed context; free 12,645 MiB at 31 C; state `RESIDENT_IDLE`; external count 7. |
| Warm reuse | `SUCCEEDED`, valid 1.0 s WAV (176,444 bytes, SHA-256 `04987571b8bcce31f2b0a0b1f8071018a8e7591602ae96b1150cbab150310a7c`). Same worker main PID 709442 and cgroup; `model_load_seconds=0.0`, `model_load_peak_allocated_mib=0.0`, inference 0.282 s, peak allocated 5117.98 MiB.  Free 12,645 MiB at 36 C; 7 external contexts; `RESIDENT_IDLE`. |
| Idle unload | With `idle_seconds: 5` and no follow-up job, unload completed in 5.96 s.  Unit inactive, cgroup empty, managed PID 709442 absent from NVML; free recovered to 22,333 MiB; state `IDLE`; 7 external contexts preserved. |
| Cancellation | A 15 s / 16-step job was cancelled via REST while the service job was `running`/`sampling`.  Final `CANCELLED`, 0 artifacts; dedicated unit stopped, cgroup empty; NVML only the 7 external contexts; free 22,328 MiB. |
| Failure / stop | The disposable dedicated unit was SIGKILLed after its service job started.  Final `FAILED` with sanitised `UPSTREAM_ERROR`, 0 artifacts; unit inactive, cgroup empty; 7 external contexts preserved; free 22,339 MiB; GPU returned to `IDLE` with no false quarantine. |
| Final | `IDLE`, dedicated unit inactive/cgroup empty, free 22,339 MiB at 30 C, 7 external contexts. |

### Execute-time recheck with a real external allocation

A disposable allocator (separate process, no signal sent, self-exit after
4 s) allocated 12,288 MiB after `admit` succeeded and before `execute`.
Fresh NVML free dropped from 22,357 MiB to 9,765 MiB, below the 11,264 MiB
threshold; `execute` withdrew admission with `wait_reason=gpu_memory` and
performed zero unit starts/stops.  The allocator exited on its own (`exit 0`)
and free memory recovered to 22,357 MiB.  An additional observer-collapse
recheck (fresh free 2,047 MiB) likewise returned `gpu_memory` with no unit
action.

### `reuse_key` switch across two managed profiles sharing the cache

Because only `medium` is cached locally, two disposable dedicated units
(`profile-a`, `profile-b`, distinct managed backends/units) sharing the same
offline cache were driven through the production `RuntimeService` and
`StableAudioAdapter` with distinct `reuse_key` values.

- `profile-a` reached `RESIDENT_IDLE` with main PID 710452, 22-process cgroup,
  one managed NVML context, free 12,629 MiB, and a valid WAV (SHA-256
  `cbd9c410d17726ce03b0695f386d457cdbc9afcf1098348d5ea4bdf08e9eb61a`).
  Its service measured model load 11.06 s and load peak allocated 8909.48 MiB.
- Switch timeline relative to profile-b admission: profile-a `stop` called at
  +0.042 s and returned at +0.640 s; before profile-b `start` at +0.806 s
  (returned +0.879 s), a snapshot at +0.873 s proved profile-a inactive,
  cgroup empty, its managed PID 710452 absent from NVML, and profile-b still
  inactive.
- `profile-b` then cold-loaded from the shared cache (service metrics:
  model load 11.137 s, load peak 8909.48 MiB) and generated a valid WAV
  (SHA-256 `da734e358961fbd718bd9753683fb1c5ecf62d6ab79367a667075ad75ca455af`),
  with main PID 710697 in 22-process cgroup and one managed NVML context at
  12,629 MiB free, 7 external contexts.  After verified stop, both units were
  inactive with empty cgroups, state `IDLE`, free 22,341 MiB, and 7 external
  contexts remained.

This switch probe used the production Runtime/Adapter pair directly because
the existing `StableAudioAdapter` declares the single fixed model id
`stable-audio@1`; two such adapters cannot coexist in one Core
`ModelRegistry`.  The real HTTP job lifecycle above ran through `create_app`
and the real Core dispatcher.  No contract was weakened.

## Existing services and cleanup

- Existing Stable Sound `GET /health` returned HTTP 200 with identical body
  before and after: `{"status":"ok","cuda_available":true,
  "default_model_cached":true,"loaded_model":null}`; existing PID 46238 was
  unchanged.
- Existing ComfyUI `GET /system_stats` returned HTTP 200 before/after with
  unchanged version `0.46.0`; PID 400374 and `comfyui.service` active state
  were unchanged.
- All seven initially observed external compute PIDs were still present in
  NVML after the run, and all temporary units/files were removed.

## Limitations and remaining defects

1. **Existing Stable Sound API mismatch (remaining defect/limitation).** The
   unmodified existing service at the inspected revision:
   - has no `POST /models/load` (would return 404, failing Studio `load()`);
   - omits `service_max_duration` from `GET /health` (the Studio adapter cannot
     qualify/publish an observed duration bound from the service response);
   - returns `GET /artifacts/{id}/metadata` in its native `Artifact`/`files`
     shape without the adapter-expected top-level `artifacts[]` entries and
     `sha256` values.

   The disposable acceptance copy added local-only shims for those three
   points.  In that copy the `/models/load` shim validates model/CUDA/cache and
   acknowledges; the actual model weights were still loaded by the real
   service during the first generation (the recorded 8909.48 MiB / ~10.6 s
   load metrics are from the real service artifact).  A production Studio
   deployment cannot rely on the unmodified existing service until the service
   API and adapter contract are aligned; no upstream service repository was
   modified here.
2. **Single cached model.** Only `medium` was available locally, so a switch
   between genuinely distinct cached models was not possible without new
   weights; the acceptance-permitted two managed profiles sharing the cache
   were exercised instead.  The switch probe does not pass through Core HTTP
   dispatch for the reason above.
3. **Physical OOM was not induced** on the shared desktop to avoid disturbing
   existing external workloads.  Failure-stop was exercised by killing only
   the disposable dedicated unit; OOM, crash, timeout, cleanup-unverified,
   quarantine and recovery paths remain covered by the passing isolated
   regressions.  `shared` remains snapshot admission and does not guarantee
   exclusive hardware access.
