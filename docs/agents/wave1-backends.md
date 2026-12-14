# Wave 1 — Backends implementation brief

You are the Backends implementation agent for Creation Studio.  Work **only**
inside the git worktree assigned to you (absolute path is given in your task
message).  Never read from or write to any other worktree, and never modify
`contracts/`, `docs/`, `prompts/` or another role's directories.

Read first: `AGENTS.md`, `prompts/agent-backends.md`, `docs/MVP_SCOPE.md`,
`docs/ARCHITECTURE.md`, `docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`,
`docs/BACKEND_SPEC.md`, `docs/GPU_LIFECYCLE.md`, `docs/ASSET_SPEC.md`,
`docs/RESEARCH.md`, `docs/ACCEPTANCE_TESTS.md`, `contracts/interfaces/*`,
`contracts/schemas/types.json`, `docs/PROGRESS.md`, `docs/DECISIONS.md`.

## Ownership

Editable: `studio/backends/`, `tests/backends/`, `ops/stable-audio/`.

Forbidden: `studio/core/`, `studio/api/`, `studio/storage/`, `studio/runtime/`,
`studio/app.py`, `migrations/`, `config/`, `web/`, `mcp/`, `tests/core/`,
`tests/runtime/`, `tests/integration/`, `contracts/`, `docs/`, root
`pyproject.toml`/`uv.lock`.

Wave 0 left `studio/backends/__init__.py` with the frozen factory:

```python
build_adapters(settings: Mapping[str, Mapping[str, object]]) -> Mapping[str, Adapter]
```

Keep that exact signature.  Implement the `studio.contracts.adapter.Adapter`
protocol (`describe`, `health`, `load`, `run`, `cancel`, `unload`) and return
`studio.contracts.runtime.Result` / `ArtifactCandidate` values.  Adapters write
artifacts only inside `plan.staging` and never touch the DB, Core or other
workspaces.

Do not add dependencies beyond what is already installed (`httpx`, stdlib).
No torch, no model downloads, no network in standard tests.

## Deliverables

### 1. Mock adapters (`studio/backends/mock/`)

- `MockAdapter` serving `mock-image`, `mock-audio`, `mock-mesh`, `mock-voxel`,
  version `1`, `mock=true`, `availability="ready"`, lane `cpu` by default
  (config can switch a model to lane `gpu` with `peak_vram_mib`).
- `describe()` returns complete public `Model` documents (all required fields
  of `types.json#/$defs/Model`): `input_schema` = `MockParameters`
  (`prompt`, `seed`, `simulate`), `resources` from configuration, sensible
  `output_formats` and `license_url: null`.
- Deterministic artifacts from `sha256(prompt + seed)` only — no IDs, clock or
  external randomness in the bytes:
  - PNG: fixed header, small checkerboard/pattern, valid CRC and zlib stream.
  - WAV: PCM16 mono 8 kHz, fixed duration, valid RIFF header.
  - GLB: valid glTF 2.0 binary with an embedded triangle buffer only.
  - Voxel JSON: `Voxel` schema conforming (`version`, `unit`, `representation`,
    `voxel_size`, `origin`, `dimensions`, `palette`, `cells`).
- `run(plan, emit)`: emit RUNNING progress at least twice (deterministic
  percentages), honour `plan.parameters["simulate"]`:
  `ok` (success), `failure` (RuntimeFault `UPSTREAM_ERROR`),
  `crash` (RuntimeFault `WORKER_CRASH`), `oom` (RuntimeFault `GPU_OOM`),
  `stall` (wait until the runtime deadline; do not raise on your own).
- `cancel(fence)`: set a per-fence flag so a subsequent `run` raises
  `RuntimeFault("CANCELLED", ...)` promptly and idempotently.
- `load(plan)` / `unload()`: count loads per `reuse_key` (exposed for tests).
- Audio produces a derived waveform PNG preview as a second
  `ArtifactCandidate` (`role="preview"`, `preview_kind="waveform"`,
  `parent_paths=(wav relative path,)`); images may produce a derived preview
  too.  Respect `limits` from `plan.parameters` only through what the runtime
  passes — never read Core settings.
- `health()` returns `"ok"`.

### 2. Stable Audio HTTP adapter (`studio/backends/stable_audio/`)

Disabled by default (`enabled: false` in configuration).  Uses `httpx` with a
fixed base URL, bearer token from a token file, redirects disabled, connect
timeout 2 s, read timeout 5 s, overall bound by `plan.timeout_seconds`.

- `describe()`: one model `stable-audio` version `1`, `mock=false`,
  `availability` from configuration (`unqualified` unless the operator marks
  it ready), `installation` (`missing`/`installed`/`unknown`), lane `gpu`,
  measured `peak_vram_mib` required when ready, `input_schema` =
  `StableAudioParameters` (`prompt`, `duration`, `seed`, `steps`, `ogg`),
  `output_formats` `["wav", "ogg"]`, `license_url: null`.
- `health()`: `GET /health` + `GET /models` with the bearer token; `ok`,
  `degraded` or `offline`.  Never raise.
- `load(plan)`: `GET /health` first, then `POST /models/load`-style call as
  documented by the fixture (use the fixture contract in
  `ops/stable-audio/openapi.fixture.yaml`); map 409/429 to
  `RuntimeFault("UPSTREAM_ERROR" | "MODEL_UNAVAILABLE")`.
- `run(plan, emit)`: `POST /audio/generate` exactly once with a JSON body and
  `Content-Length`; map parameters (`prompt`, `duration` bounded by
  `min(30, service_max_duration)`, `seed`, `steps`, `ogg`); then poll
  `GET /jobs/{id}` translating `queued/running` stage + `completed_steps` into
  `Progress`, terminal `succeeded/failed/cancelled`, upstream `interrupted` →
  failed with `code=interrupted`; then `GET /artifacts/{job_id}/metadata` and
  `GET /artifacts/{job_id}?format=wav|ogg` using fixed paths only (never the
  metadata `path`/`download_url`); validate size and the WAV/OGG header; write
  files into `plan.staging`; return WAV as `source` and OGG as `derived` when
  requested.
- Lost `POST` response → `RuntimeFault("UPSTREAM_UNKNOWN", ...)`, never
  auto-retry.
- `cancel(fence)`: `POST /jobs/{id}/cancel` then confirm via `GET`; if not
  confirmed in time, raise `RuntimeFault("CLEANUP_UNVERIFIED", ...)`.
- `unload()`: `POST /models/unload`; treat 409 as non-fatal.
- Never log the token, prompt text, upstream raw errors or paths.

### 3. `ops/stable-audio/`

- `openapi.fixture.yaml`: a small, non-secret fixture of the upstream contract
  used by the adapter tests (health, models, generate, jobs, cancel, metadata,
  artifacts, unload).
- `studio.backend.example.yaml`: the `backends.stable-audio` configuration
  block (base_url, token_file, unit, service_max_duration) with
  `enabled: false` and a comment that the existing Stable Audio service must
  stay untouched and independently usable.
- `README.md`: how to point the adapter at an operator-provisioned dedicated
  instance (separate port/token/output/SQLite, read-only model cache mount),
  and the fact that real generation is out of scope for this phase.

### 4. `tests/backends/` (offline)

- `test_mock_determinism.py` (A11): same prompt+seed → identical SHA-256 and
  byte-identical PNG/WAV/GLB/voxel; independent parsers (`zlib`+`struct` for
  PNG, `wave` for WAV, `struct`+`json` for GLB, `json` for voxel); different
  seed → different bytes; media bytes independent of job id and clock.
- `test_mock_failures.py` (A07/A08): `failure`/`crash`/`oom` raise the mapped
  `RuntimeFault`; `stall` blocks until cancelled; `cancel` before/after start;
  `load` counted once per `reuse_key`; `unload` resets.
- `test_mock_contracts.py` (A01): every `describe()` document validates
  against `Model`; every `Result` artifact matches the declared format and
  media type; staging containment.
- `test_stable_audio_http.py` (A15): drive the adapter through
  `httpx.MockTransport` (no sockets): load/queued/progress/cancel/unload/
  metadata/download, 409/429 mapping, connect error, read timeout, broken
  response, lost POST response (`UPSTREAM_UNKNOWN`) and a single POST
  assertion.  Also assert the token never appears in logs or errors.
- `test_stable_audio_disabled.py`: with `enabled: false` the factory does not
  construct a network client and the model is not advertised as ready.

Use only stdlib, `httpx`, `pytest`, `pytest-asyncio`.  No sleeps longer than a
few milliseconds.

## Quality bar

- `uv sync --locked --extra test` then `uv run pytest tests/backends -q` must
  pass.  `uv run pytest tests/core -q` must still pass (Core imports your
  factory; returning an empty map when `backends` is empty is acceptable, but
  the wave 0 stub behaviour must not crash Core).
- The deterministic bytes must be produced without `PIL`, `numpy` or `torch`.
- Do not modify the existing Stable Audio service or repository.

## Commit and report

Commit on your branch: `feat(backends): deterministic mocks and Stable Audio HTTP adapter`.

Report: base/HEAD SHA, changed paths, commands and results, test counts,
which A0x criteria are covered, the fixture assumptions about the upstream
contract, and anything that needs an operator-provisioned instance.
