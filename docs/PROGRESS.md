# Implementation progress log

This file is the persistent hand-off record for the implementation waves.  It is
updated by the lead implementation agent after every verified phase.

Baseline: `08ef632` (Codex specification baseline; `4656e7c` plus the idle-VRAM
clarification).

## Status board

| Wave | Scope | State | Evidence |
|---|---|---|---|
| 0 | Shared foundation (package, contracts, config, DB schema, fake API, dev commands) | **done** | `uv run pytest tests/core` → 44 passed |
| 1 | Core engine, Runtime ownership, Backends mocks | **done** | `uv run pytest` → 321 passed (core 112, runtime 117, backends 92) |
| 2 | Frontend, MCP, Integration tests | in progress | — |
| 3 | Stable Audio HTTP fixture integration | adapter + fixtures landed in wave 1; wiring review pending | `tests/backends/test_stable_audio_http.py` |
| 4 | Codex audit (separate phase) | not started | — |

## Wave 0 — shared foundation

Delivered on `main` at `8e4ee8e`:

- `pyproject.toml`, `uv.lock`, `.gitignore`; Python 3.12 via uv, test extra with
  `pytest`, `pytest-asyncio`, `openapi-spec-validator`.
- `studio/contracts/{runtime,adapter}.py`: exact mirrors of
  `contracts/interfaces/*.pyi`; parity enforced by
  `tests/core/test_contract_parity.py`.
- `studio/core/config.py`: typed settings, profiles, token digests,
  constant-time authentication, scope/role validation.
- `studio/core/db.py` + `migrations/0001_init.sql`: WAL, `foreign_keys=ON`,
  `busy_timeout=5s`, `synchronous=FULL`, versioned migrations with
  `PRAGMA user_version` and backup-before-destructive.
- `studio/core/{clock,container,cursor,ratelimit,registry,schema,sessions}.py`.
- `studio/api/{errors,deps,bodies,pagination,session,projects,catalog,gpu}.py`.
- `studio/api/fake.py` + `studio/api/fixtures.py`: test-only contract-shaped API
  with deterministic media, bearer auth, idempotency, Range export, inspection
  previews and import.
- Wave 0 factory stubs at the frozen composition-root signatures.
- `config/studio.yaml`, `config/managed.example.yaml`, `config/tokens.example`.
- 44 tests: contract parity, model-free import boundary, boot/auth/session/
  Origin/rate limit, config validation, migrations, fake API, cursor tampering,
  Range 206/416.

## Wave 1 — engine, ownership and mocks

Branches and merge commits:

| Role | Branch HEAD | Merge |
|---|---|---|
| Core | `e2feb2b` | `e6c669c` |
| Runtime | `cc7033f` | `580ba3c` |
| Backends | `796c2d9` | `f458acf` |
| Startup-order fix | `3d7e053` | direct on `main` |

Core (`studio/core/{jobs,assets,dispatch,media}.py`, `studio/storage/objects.py`,
`studio/api/{jobs,assets}.py`, 68 new tests):

- idempotent submit/import with canonical request hashes, queue limits,
  per-principal rate limits, model snapshot and digest;
- durable state machine validated against `job-transitions.json`, fenced
  progress with 1 Hz throttling, CAS terminal commits;
- dispatcher with GPU 1 / CPU 2 / remote 1 slots, interactive fairness
  (3 interactive then oldest normal), head-of-line GPU blocking, wait-reason
  persistence and 30-minute wait expiry;
- object store with symlink/hardlink/`..`/absolute rejection, fsync +
  atomic rename, orphan quarantine, Range 206/416;
- restart recovery to `INTERRUPTED/RESTARTED`, staging cleanup, slot release;
- full `/v1/jobs` and `/v1/assets` REST surface, contract-validated responses.

Runtime (`studio/runtime/*`, `ops/runtime/*`, 117 tests):

- host `flock`, managed-unit reclaim on start, quarantine on unverified cleanup;
- fake and `nvidia-smi` observers (2 s interval, 6 s stale, 3 failures →
  OFFLINE), thermal hysteresis (80 °C block / 75 °C × 2 release);
- fence registry with cancel-before-execute, per-fence serialisation;
- `admit` precedence quarantined → offline → external → thermal → memory;
- execute supervision with LOADING/RUNNING emission, warm reuse by
  `reuse_key`, deadline enforcement, OOM/crash/timeout/cancel mapping;
- `finish(keep_warm)` with idle deadline on the monotonic clock, stale-timer
  generation guard, different-key reclaim ordering;
- `Gpu` status document validated against the contract; no external PID is
  ever signalled.

Backends (`studio/backends/*`, `ops/stable-audio/*`, 92 tests):

- deterministic PNG/WAV/GLB/voxel JSON from `sha256(prompt+seed)`, valid
  independent parsers, waveform/image previews, provenance parents;
- `simulate=ok|failure|crash|oom|stall`, cancel flags, load counting per
  `reuse_key`;
- Stable Audio HTTP adapter behind a disabled-by-default feature flag with an
  `httpx.MockTransport` fixture suite (load, poll, cancel, metadata, download,
  409/429, timeout, disconnect, lost POST → `UPSTREAM_UNKNOWN`,
  exactly one POST, token never logged);
- `ops/stable-audio/` fixture OpenAPI, configuration example and README.

Integration evidence (real Core + real Runtime fake mode + real mock adapters,
offline, via `TestClient`):

- image/audio/mesh/voxel jobs reach `SUCCEEDED` with contract-valid assets;
- WAV job registers a waveform preview; PNG inspection returns an image preview;
- GPU-lane jobs succeed with `RESIDENT_IDLE` warm state afterwards;
- `simulate=failure|oom|crash` terminate `FAILED` with `UPSTREAM_ERROR`,
  `GPU_OOM`, `WORKER_CRASH`;
- cancel during `RUNNING` ends `CANCELLED` with zero artifacts;
- restart with a stalling job yields `INTERRUPTED` + `RESTARTED`;
- the model-free import boundary holds (no torch/CUDA/inference SDK).

Startup order was corrected to `runtime.start()` (host lock, worker reclaim)
→ `container.start()` (migrations, staging reconcile, `INTERRUPTED`, slot
release) → dispatcher, per `docs/GPU_LIFECYCLE.md` (see `docs/DECISIONS.md` D13).

## Open issues

- **Contract conflict — upstream `interrupted`**: `docs/BACKEND_SPEC.md` asks
  for `error.code=interrupted`, but `ErrorCode` in
  `contracts/schemas/types.json` has no such value.  The adapter maps the
  upstream state to `UPSTREAM_ERROR` with the message "The upstream job was
  interrupted".  A future contract revision may add the code; until then the
  contract is authoritative.
- **Idempotent replay versus model availability**: `JobRepository.submit`
  validates the model before checking the idempotency row, so replaying an
  accepted job after its model was disabled returns 503 instead of the original
  job.  Low impact; flagged for the audit.
- **Physical asset GC**: tombstoned assets keep their files; only orphan and
  staging cleanup is implemented (allowed by `docs/ASSET_SPEC.md`).
- **Hardware**: A16 (real GPU/NVML/systemd/Stable Audio) is not executed and is
  not claimed.  See `ops/runtime/README.md` and `ops/stable-audio/README.md`.
- **Real Stable Audio**: adapter is fixture-tested only, disabled by default,
  and requires an operator-provisioned dedicated instance.

## Integration order

Core → Runtime → Backends → Core wiring → Frontend/MCP → Tests, as defined in
`docs/IMPLEMENTATION_PLAN.md` and `docs/INTEGRATION.md`.
