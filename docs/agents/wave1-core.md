# Wave 1 — Core implementation brief

You are the Core implementation agent for Creation Studio.  Work **only** inside
the git worktree assigned to you (absolute path is given in your task message).
Never read from or write to any other worktree, and never modify
`contracts/`, `docs/`, `prompts/` or another role's directories.

Read first, in this order:

1. `AGENTS.md`
2. `prompts/agent-core.md`
3. `docs/MVP_SCOPE.md`, `docs/ARCHITECTURE.md`, `docs/TASKS.md`,
   `docs/IMPLEMENTATION_PLAN.md`, `docs/ACCEPTANCE_TESTS.md`
4. `docs/API_SPEC.md`, `docs/DATABASE_SPEC.md`, `docs/JOB_LIFECYCLE.md`,
   `docs/ASSET_SPEC.md`, `docs/SECURITY.md`, `docs/BACKEND_SPEC.md`,
   `docs/GPU_LIFECYCLE.md`
5. `contracts/openapi.yaml`, `contracts/schemas/types.json`,
   `contracts/interfaces/*`
6. `docs/PROGRESS.md`, `docs/DECISIONS.md`

Wave 0 already delivered (do not regress it): `studio/contracts/*`,
`studio/core/{config,db,clock,container,cursor,ratelimit,registry,schema,sessions}.py`,
`studio/api/{errors,deps,bodies,pagination,session,projects,catalog,gpu}.py`,
`studio/api/fake.py`, `studio/api/fixtures.py`, `migrations/0001_init.sql`,
`config/*`, and 44 passing tests in `tests/core/`.

## Ownership

Editable: `studio/api/`, `studio/core/`, `studio/storage/`, `studio/contracts/`
(only if parity with `contracts/interfaces` is preserved), `studio/app.py`,
`studio/__init__.py`, `migrations/`, `config/`, `tests/core/`, root
`pyproject.toml` / `uv.lock` / `.gitignore`.

Forbidden: `studio/runtime/`, `studio/backends/`, `web/`, `mcp/`,
`tests/integration/`, `tests/e2e/`, `.github/`, `contracts/`, `docs/`,
`prompts/`.  The Runtime and Backends roles replace their own factory stubs in
parallel.  Your code must keep calling
`studio.backends.build_adapters(settings.backends)` and
`studio.runtime.build_runtime(settings.runtime, adapters)` with exactly those
signatures.

Do not add heavy dependencies (no torch, no CUDA, no inference SDK, no
network client beyond `httpx`).  Standard tests must run offline with
`uv run pytest tests/core`.

## Deliverables

### 1. `studio/storage/`

- `studio/storage/__init__.py`, `studio/storage/objects.py`.
- `ObjectStore` rooted at `<data_dir>/objects` with staging at
  `<data_dir>/staging/<fence>`:
  - `new_staging(fence)` creates a private directory and fails if it already
    exists.
  - `collect(candidates, staging, job, ...)` validates every
    `ArtifactCandidate` from `Runtime.execute`:
    - `relative_path` must be a normal relative path: no absolute path, no
      `..`, no symlink, no hardlink (`st_nlink != 1`), regular file only,
      contained by `staging` after `resolve()`.
    - enforce `limits.max_artifacts`, `limits.max_job_bytes`,
      `limits.store_bytes - limits.reserve_bytes` (free-space check on the
      data filesystem) and a non-empty file.
    - copy into a Core-owned temporary file, hash SHA-256 while copying,
      fsync file and directory, then atomically rename to
      `objects/<uuid[:2]>/<uuid>` (same filesystem, `os.replace`).
    - return collected metadata (path, bytes, sha256, format, media_type,
      role, preview_kind, parents, metadata).
  - `discard(collected)` removes already-placed files when a later step fails.
  - `cleanup_staging(fence)`, `cleanup_all_staging()`.
  - `recover_orphans(known_keys)` moves unregistered object files into
    `<data_dir>/quarantine/` (never delete data blindly) and returns counts.
  - `read_range(path, range_header)` implementing a single byte range:
    returns `(status, start, end, total)` with 200/206/416 semantics; invalid
    ranges raise the same shape as the API layer expects.
- Unit tests in `tests/core/test_storage.py` for: symlink, hardlink, `..`,
  absolute path, oversized file, disk-full simulation (monkeypatch
  `os.fsync`/`shutil.copyfileobj` or the free-space probe), atomic placement,
  orphan recovery, Range 206/416 byte equality.

### 2. `studio/core/jobs.py`

`JobRepository` (sync SQLite work, no long I/O inside transactions):

- `submit(principal, payload, idempotency_key)`:
  - validate model via `container.registry`; unknown model → 404; not `ready`
    → 503 `MODEL_UNAVAILABLE`; missing/disabled backend → 503.
  - validate `payload["parameters"]` with the model's `input_schema`
    (Draft 2020-12).  Apply the schema defaults and reject undefined keys and
    non-finite numbers.  Normalise the request JSON canonically for the
    idempotency hash (sorted object keys, array order preserved).
  - `input_asset_ids` must exist, be non-tombstoned and belong to the same
    project (else 404/422); persist them in `job_inputs` with ordinals.
  - enforce queue limits: total non-terminal (`limits.queue_total`), per
    principal (`limits.queue_per_principal`), generate rate limit
    (`limits.generate_per_minute` → 429 with `Retry-After`).
  - `priority=interactive` requires `operator` role; agents are forced to
    `normal` (do not error).
  - `principal_id` always comes from the authenticated principal, never from
    the body.
  - idempotency: `(principal, "submit", key)`; same canonical hash returns the
    original job (current state) with 202; different hash → 409
    `IDEMPOTENCY_CONFLICT`; insert the idempotency row in the same transaction
    as the job.
  - store the model snapshot (`model_json`, `model_digest`, `backend_id`,
    `lane`, `timeout_seconds`, `mock`, `modality`), `accept_seq` (max+1),
    `wait_deadline_at` = created + `limits.gpu_wait_seconds` for the gpu lane,
    progress `{"stage": "queued", "percent": null}`, revision 0.
- `get(principal, job_id)` / `list(principal, project_id, state, limit, cursor)`:
  keyset pagination by `accept_seq DESC`, cursor signed with
  `container.cursor_secret`, scope includes project/state; tombstoned assets
  and foreign projects → 404; `artifact_ids` = non-preview assets ordered by
  ordinal (D5).
- `request_cancel(principal, job_id)`:
  - issuer or any operator in the project; otherwise 403.
  - `QUEUED` → `CANCELLED` immediately (no artifacts).
  - non-terminal running states → `CANCELLING` (persist intent), return the
    job; the dispatcher performs the stop and final CAS.
  - terminal → return the current job unchanged (idempotent).
- State transitions must validate against `contracts/interfaces/job-transitions.json`.
  Provide a helper `_transition(connection, job_id, expected_states, new_state, ...)`
  doing a conditional `UPDATE ... WHERE id=? AND state IN (...)` and bumping
  `revision`.  Progress updates are fenced: ignore progress from a fence that
  no longer matches `jobs.fence`, ignore backwards percentages inside the same
  stage, and throttle normal progress to at most 1 Hz (state changes always
  apply).
- `recover_after_restart()`:
  - `PREPARING/LOADING/RUNNING/POST_PROCESSING/CANCELLING` → `INTERRUPTED`
    with `error = {"code": "RESTARTED", "message": "Interrupted"}`.
  - `QUEUED` stays queued (input pins survive restart).
  - `SUCCEEDED` untouched.
  - release every `slots` row, clear fences, delete incomplete staging.
  - return a summary used by the startup audit log.

### 3. `studio/core/assets.py`

`AssetRepository`:

- `import_asset(principal, project_id, filename, data, idempotency_key)`:
  - filename validation (no separators, control chars, 1–120 chars), size
    limit `limits.upload_bytes` on actual bytes, media detection from bytes
    (PNG/WAV/GLB/voxel-json; OGG allowed; unknown → 415).
  - idempotency `(principal, "import", key)` over project + normalised
    filename + raw-bytes SHA-256; same → 201 original; different → 409; the
    original asset tombstoned → 404 (no resurrection).
  - store bytes through `ObjectStore`, then DB row in one commit.
- `get`, `list` (project, modality, tag, keyset by `created_at DESC, id DESC`),
  `patch_tags` (array replacement), `delete` (operator + `asset:delete`;
  tombstone in one transaction; 409 if referenced by a non-terminal job input;
  repeat delete → 204), `inspection` (registered metadata + previews only),
  `artifacts_for_job`.
- `insert_generated(...)` used by the dispatcher inside the success
  transaction: assets + `asset_parents` + `asset_tags` + `asset_inspections`
  + job state `SUCCEEDED` + slot release, all in one `BEGIN IMMEDIATE`.
  If the CAS fails (e.g. cancel won), delete the newly placed files and do not
  publish the assets.
- Mock preview requirement: when a generated asset has no preview candidate,
  Core may register the asset's own content as its preview only for images
  (ASSET_SPEC allows this).  For WAV, rely on the adapter's waveform preview.

### 4. `studio/core/dispatch.py`

`Dispatcher` owns the single scheduling loop and the per-job execution task.

- `start()` / `close()` called from the ASGI lifespan (after
  `runtime.start()`), `close()` cancels tasks and awaits them.
- Tick every 1 s or on a wake event.  Lanes: gpu 1, cpu 2, remote 1
  (`slots` table).
- Candidate selection per lane: among `QUEUED` jobs, `interactive` first,
  but when `lane_policy.interactive_streak >= 3` and an executable `normal`
  candidate exists, pick the oldest `normal` and reset the streak.  GPU is
  head-of-line: if the head GPU job cannot be admitted, do not start later GPU
  jobs in the same tick.
- Claim transaction: `QUEUED → PREPARING`, assign fence UUID, slot, timeout
  deadline, clear wait_reason, bump revision.  Only one claim per slot.
- Build `Plan`: job_id, fence, backend_id, model id/version, reuse_key
  (`sha256` over canonical JSON of backend/profile/model/version/lane/
  peak_vram_mib and the adapter load settings digest; never prompt/seed),
  lane, peak_vram_mib, timeout_seconds, parameters, inputs (resolved asset
  paths), staging path.
- GPU admission: call `runtime.admit(plan)`.  If a `WaitReason` is returned,
  revert `PREPARING → QUEUED` in one transaction (release slot/fence, persist
  the wait reason), keep the original wait deadline, and stop starting GPU
  jobs this tick.  Wait deadline exceeded → terminal `FAILED` with
  `RESOURCE_WAIT_EXPIRED` (only before any inference request).
- Execute: `await runtime.execute(plan, emit)` where `emit` persists progress
  through `JobRepository` (fence-checked, throttled) and switches
  `PREPARING/LOADING → RUNNING` on the first RUNNING emit.
- Timeout: `plan.timeout_seconds` measured from the PREPARING commit; the
  dispatcher enforces it with `asyncio.timeout`, calls `runtime.cancel`,
  `runtime.finish(fence, keep_warm=False)` and finishes `FAILED/TIMEOUT`.
- Success: `runtime.finish(fence, keep_warm=True)` first (so a concurrent
  cancel can force `keep_warm=False`), then collect artifacts, then one
  success transaction.  If the cancel intent was persisted before the success
  CAS, do not publish artifacts; call `finish(keep_warm=False)` and finish
  `CANCELLED`.
- Failure mapping: `RuntimeFault.code` in
  `{TIMEOUT, GPU_OOM, WORKER_CRASH, UPSTREAM_ERROR, UPSTREAM_UNKNOWN,
  ARTIFACT_INVALID, CLEANUP_UNVERIFIED, CANCELLED, INTERNAL}`; `CANCELLED` →
  `CANCELLED`, `CLEANUP_UNVERIFIED` → `FAILED` and stop GPU claims until the
  runtime reports recovery.  Always call `finish(keep_warm=False)` on failure.
- Cancel path: `runtime.cancel(fence)`, await the execution task, then
  `finish(keep_warm=False)`, then `CANCELLING → CANCELLED` (or `FAILED` if the
  stop could not be verified → `CLEANUP_UNVERIFIED`).
- Never call `admit` for the next job in a lane before the previous slot's
  terminal commit is durable.
- Write an `audit_log` row for startup recovery, cleanup failures and
  quarantine transitions.  Never log prompts, credentials or host paths.

### 5. API endpoints

Implement in `studio/api/jobs.py` and `studio/api/assets.py`, registered in
`studio/api/__init__.py`:

- `POST /v1/jobs` (202 + `Location`, `Idempotency-Key` required)
- `GET /v1/jobs` (`project_id` required, `state` optional, `limit`, `cursor`)
- `GET /v1/jobs/{job_id}`
- `POST /v1/jobs/{job_id}/cancel`
- `GET /v1/assets` (`project_id` required, `modality`, `tag`, `limit`, `cursor`)
- `POST /v1/assets` (`project_id`, `filename`, `Idempotency-Key`, octet-stream)
- `GET/PATCH/DELETE /v1/assets/{asset_id}`
- `GET /v1/assets/{asset_id}/content` (`Range`, `download`)
- `GET /v1/assets/{asset_id}/inspection`

Every response must satisfy the matching schema in
`contracts/schemas/types.json`; validate in tests.  Error envelope, scope
checks, 401/403/404/409/413/415/416/422/429/503 semantics follow
`docs/API_SPEC.md`.  `PATCH` body is `AssetPatch`; `DELETE` is operator-only.
Content responses set `Accept-Ranges`, `Content-Length`, `Content-Disposition`,
`X-Content-Type-Options: nosniff`; 206 sets `Content-Range`; 416 sets
`Content-Range: bytes */<total>`.

### 6. Wiring

- `studio/core/container.py`: add `objects` (`ObjectStore`), `jobs`,
  `assets`, `dispatcher`; `start()` runs migrations, catalog sync, startup
  recovery (runtime already started by the app), and starts the dispatcher;
  `close()` stops the dispatcher.
- `studio/app.py`: keep the existing factory signature; ensure lifespan order
  is: `container.start()` (DB + recovery) → `runtime.start()` → dispatcher →
  serve; shutdown: dispatcher → `runtime.close()`.
  Startup order matters: the runtime must be started and verified before the
  dispatcher claims GPU jobs.  If `runtime.start()` raises `RuntimeFault`,
  start in CPU-only degraded mode (log the public code, keep CPU/mock working,
  report GPU `OFFLINE`/`QUARANTINED`) instead of crashing the whole API.
- Keep `studio/api/fake.py` working and contract-valid.

## Tests (all in `tests/core/`, offline)

Keep the 44 wave 0 tests green.  Add at least:

- `test_idempotency.py` — A03: concurrent duplicate submit → one row; same key
  different body → 409; 422 schema mismatch; actor cannot be spoofed; 202 +
  Location; replay does not consume a new queue slot.
- `test_jobs_api.py` — list filters, cursor tampering, project isolation,
  operator sees agent jobs, agent cannot read another project, cancel
  permissions.
- `test_dispatch.py` — A04/A05: with a scripted `FakeRuntime` in
  `tests/core/fakes.py`: GPU exclusivity (never two concurrent executes), CPU
  two in parallel, interactive fairness (3 interactive then oldest normal),
  head-of-line blocking, wait reason persisted, wait deadline expiry,
  cancel at QUEUED / LOADING / RUNNING / POST_PROCESSING barriers, stale fence
  progress ignored, success-vs-cancel CAS decides exactly once.
- `test_recovery.py` — A06: seed every non-terminal state, restart, assert
  `INTERRUPTED` + `RESTARTED`, QUEUED preserved, SUCCEEDED preserved, slots
  released, staging removed, orphan objects quarantined.
- `test_assets_api.py` — A09/A10/A11/A12: import idempotency, tombstone,
  409 while used as input, tag replacement, inspection shape, Range 206/416,
  unsupported media, unsafe filenames, non-finite parameters rejected,
  disk-full injection leaves no partially published asset.
- `test_artifact_commit.py` — A09: inject failure before rename, after rename
  before DB commit, and inside the DB transaction; assert zero partial
  publication and no orphan files left registered.

Use `tmp_path`, `FakeClock`, fixed UUIDs and fixture bytes.  Never use the
network, CUDA, real backends or the real runtime.  Put shared fakes in
`tests/core/fakes.py` (a `FakeRuntime` implementing the `Runtime` protocol with
scripted results/waits/faults, plus a `FakeAdapter` only if needed).

## Quality bar

- `uv sync --locked --extra test` then `uv run pytest tests/core -q` must pass.
- No `TODO` left in code paths that the tests exercise.
- Keep functions small and typed; follow the existing module style.
- Do not change `contracts/`.  If the specification is contradictory, record
  the conflict in your final report and pick the least surprising behaviour
  consistent with `docs/DECISIONS.md`.

## Commit and report

Commit on your branch with a message like
`feat(core): job engine, assets, dispatcher and REST endpoints`.

Report: base SHA, HEAD SHA, changed paths, exact commands and result summary,
test counts, which A0x criteria are covered by which test, and every
unresolved issue or assumption.  Do not claim a criterion is covered if its
test is skipped.
