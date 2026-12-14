# Implementation progress log

Persistent hand-off record for the implementation waves, updated by the lead
implementation agent after every verified phase.

Baseline: `08ef632` (Codex specification baseline; `4656e7c` plus the idle-VRAM
clarification).

## Status board

| Wave | Scope | State | Evidence |
|---|---|---|---|
| 0 | Shared foundation (package, contracts, config, DB schema, fake API, dev commands) | **done** | `uv run pytest tests/core` → 44 passed at the time |
| 1 | Core engine, Runtime ownership, Backends mocks | **done** | merged; 321 passed before wave 2 |
| 2 | Frontend, MCP, Integration tests | **done** | `uv run pytest` → **374 passed, 1 skipped** (browser opt-in); A13 browser smoke passed in Chromium 160 + Firefox 162; `web` 34 tests; `mcp` 101 tests |
| 3 | Stable Audio HTTP fixture integration | **adapter + fixtures done**; real instance is an operator gate | `tests/backends/test_stable_audio_http.py` (92 backends tests) |
| 4 | Codex audit (separate phase) | not started | — |

Final model-free verification command:

```sh
uv sync --locked --extra test
uv run pytest                     # 374 passed, 1 skipped (A13 browser opt-in)
(cd web && npm ci && npm run build && npm test)
(cd mcp && uv sync --locked && uv run pytest)
```

## Wave 0 — shared foundation

Commit `8e4ee8e`:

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

| Role | Branch HEAD | Merge |
|---|---|---|
| Core | `e2feb2b` | `e6c669c` |
| Runtime | `cc7033f` | `580ba3c` |
| Backends | `796c2d9` | `f458acf` |
| Startup-order fix | `3d7e053` | direct on `main` |
| Upstream `interrupted` mapping | `188bd84` | direct on `main` |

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
  409/429, timeout, disconnect, lost POST → `UPSTREAM_UNKNOWN`, exactly one
  POST, token never logged);
- `ops/stable-audio/` fixture OpenAPI, configuration example and README.

Integration evidence (real Core + real Runtime fake mode + real mock adapters,
offline, via `TestClient`):

- image/audio/mesh/voxel jobs reach `SUCCEEDED` with contract-valid assets;
- WAV jobs register a waveform preview; PNG inspection returns an image preview;
- GPU-lane jobs succeed and leave `RESIDENT_IDLE`;
- `simulate=failure|oom|crash` terminate `FAILED` with `UPSTREAM_ERROR`,
  `GPU_OOM`, `WORKER_CRASH`;
- cancel during `RUNNING` ends `CANCELLED` with zero artifacts;
- restart with a stalling job yields `INTERRUPTED` + `RESTARTED`;
- the model-free import boundary holds (no torch/CUDA/inference SDK).

Startup order was corrected to `runtime.start()` (host lock, worker reclaim)
→ `container.start()` (migrations, staging reconcile, `INTERRUPTED`, slot
release) → dispatcher, per `docs/GPU_LIFECYCLE.md` (`docs/DECISIONS.md` D13).

## Wave 2 — clients and acceptance

| Role | Branch HEAD | Merge |
|---|---|---|
| Frontend | `7a79acd` | `e465a57` |
| MCP | `05240b0` | `31e2805` |
| Integration QA | `c641ba0` | `5093836` |
| Integration fixes | `92e0afc`, `c45a838`, later commits on `main` | direct on `main` |

Frontend (`web/`, 34 Vitest tests):

- Vite + React + TypeScript, strict types generated from `contracts/openapi.yaml`;
- screens: Login, Dashboard, Generate, Jobs, Assets, Models & Backends, GPU,
  Settings; schema-driven forms with JSON fallback; polling with backoff;
- PNG/WAV/OGG/video viewers, `model-viewer` GLB, instanced voxel view capped at
  4096 cells with a visible thinning notice;
- cookie session, no token in `localStorage`; exact-Origin behaviour left to the
  server; accessibility labels, `aria-live` errors, indeterminate progress.

MCP (`mcp/`, 101 tests, own `uv.lock`):

- official Python MCP SDK stdio server `creation-mcp`, 12 tools matching
  `contracts/interfaces/mcp-tools.json`;
- `submit_job` accepts the JobSubmit-shaped `model` object (flat
  `model_id`/`model_version` aliases retained) and returns the Job immediately;
- `export_asset` returns a relative URL and metadata, never writes files;
- `inspect_asset(inline_image=true)` inlines only the first PNG preview
  ≤ 512 KiB; token read from `CREATION_TOKEN_FILE`, never logged; stdout is
  protocol-only;
- client examples and recorded connections for OpenCode 2.5.1, Codex 0.177.3
  (tool call verified) and Claude Code 2.1.345.

Integration QA (`tests/integration`, `tests/e2e`, `.github/workflows`, 45
integration tests + 2 MCP stdio E2E tests):

- `ACCEPTANCE_MATRIX.md` maps A01–A17 to executed tests or explicit skips;
- contract validation, route-table comparison, all response kinds;
- real app E2E: auth matrix, idempotency races, GPU exclusivity, CPU
  parallelism, interactive fairness, cancellation at every barrier, restart
  recovery, artifact commit failures, Range, imports, previews, 429/503;
- MCP stdio round trip and error parity; browser smoke is opt-in but was
  executed locally in Chromium and Firefox (see A13).

Integration fixes made on `main` during review:

1. `92e0afc` — sessions are bound to the credential digest, so token rotation
   invalidates existing sessions (A02, `SECURITY.md`); migration 0002.
2. `c45a838` — the managed example's all-digit digest must be quoted for YAML;
   a test loads every shipped configuration.
3. `studio/app.py` — same-origin serving of `web/dist` with SPA fallback while
   keeping `/v1` JSON errors.
4. KI-1 (A12) — a disabled mock backend now advertises `availability:
   "disabled"` and submission returns `503 MODEL_UNAVAILABLE` instead of 404.
5. KI-2 (A03) — idempotent replay is checked before model availability and is
   re-normalised against the stored model snapshot, so a known key still
   returns the original job after the model is disabled/removed.
6. MCP `submit_job` now accepts the contract's `model` object, matching
   `docs/MCP_SPEC.md`; the integration E2E test passes.

Both QA defects were fixed and their strict-xfail markers removed; see
`tests/integration/KNOWN_ISSUES.md`.

## Open issues / limitations

- **A16 real hardware**: not executed and not claimed.  Conditions are recorded
  in `tests/integration/ACCEPTANCE_MATRIX.md`, `ops/runtime/README.md` and
  `ops/stable-audio/README.md`.
- **Real Stable Audio**: adapter is fixture-tested only, disabled by default,
  and requires an operator-provisioned dedicated instance.
- **A13 browser record**: executed locally with Playwright Chromium 160 and
  Firefox 162 (both viewports).  The browser test is opt-in and not part of CI;
  Playwright is not a project dependency.
- **Contract conflict — upstream `interrupted`**: `docs/BACKEND_SPEC.md` asks
  for `error.code=interrupted`, but `ErrorCode` has no such value; mapped to
  `UPSTREAM_ERROR` with a sanitised message (`docs/DECISIONS.md` D15).
- **Physical asset GC**: implemented.  Deletion tombstones the row, keeps
  provenance, removes preview references and reclaims the object file after
  in-flight streams finish, retrying on restart; capacity accounting includes
  tombstoned and quarantine bytes.
- **CI**: `.github/workflows/ci.yml` is committed but was not executed on
  GitHub in this environment; the same commands were run locally.  The release
  job includes the real stdio MCP E2E and an opt-in browser job runs Chromium
  and Firefox.

## Integration order

Core → Runtime → Backends → Core wiring → Frontend/MCP → Tests, as defined in
`docs/IMPLEMENTATION_PLAN.md` and `docs/INTEGRATION.md`.
