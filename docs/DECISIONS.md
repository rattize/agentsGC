# Implementation decisions

Decisions taken while implementing the specification baseline.  Each entry
records the specification reference, the interpretation and the reason.  Any
change that would alter a shared contract must follow the change procedure in
`docs/IMPLEMENTATION_PLAN.md` instead of being recorded here.

## D1 — Toolchain

Python 3.12 is selected through uv (`requires-python = ">=3.12,<3.13"`).  The
web client is built with Node 22 (installed under `~/.local/opt/node-v22.14.0`
and exposed on `PATH` through `~/.local/bin`).  No model weights, CUDA runtime
or inference SDK is installed for the standard test suite.

## D2 — Configuration shape

A single YAML document holds shared `projects`/`auth`/`limits` plus optional
`profiles.{mock,fake-api,managed}` overrides.  Only token SHA-256 digests are
stored in configuration; plaintext lives in a client-only file
(`config/tokens.example` documents the development fixtures).  `managed`
requires an explicit configuration file and explicit principals.

## D3 — Origin policy

`auth.allowed_origins` is enforced exactly (no prefix matching) for login and
for every cookie-authenticated state-changing request.  When the list is empty
(development profiles) the check is disabled so loopback CLI/tests work; the
managed example sets it.  Bearer clients never require an Origin.

## D4 — Fake API versus mock profile

`fake-api` is an in-memory, deterministic, contract-shaped fixture server used
by GUI/MCP client development.  `mock` is the real control plane with
deterministic mock adapters and SQLite.  The fake API enforces the same auth,
scope, error envelope and schema rules so client code does not diverge.

## D5 — `Job.artifact_ids`

`artifact_ids` lists the job's `source` and `derived` assets ordered by asset
ordinal.  `preview` assets are excluded from the job summary and are reached
through `inspection.previews`.  This keeps previews from inflating the
"artifacts per job" limit.

## D6 — Slots and fairness

Slots are fixed as `gpu:0`, `cpu:0`, `cpu:1`, `remote:0` (GPU 1, CPU 2,
remote 1).  `jobs.priority_rank` stores 0 for `interactive` and 1 for `normal`
so the claim index `(lane, state, priority_rank, accept_seq)` supports the
fairness rule without SQL string comparisons.  `lane_policy.interactive_streak`
persists the consecutive interactive count.

## D7 — Rate limiting

Admission limits are process-local sliding windows (single Core instance).  A
restart intentionally resets short windows.  Rejected requests do not consume a
slot; `Retry-After` is returned in whole seconds.

## D8 — Migrations

`PRAGMA user_version` is the schema version.  Each `migrations/NNNN_*.sql` runs
inside `BEGIN IMMEDIATE ... COMMIT`.  Migrations containing `DROP TABLE`,
`DROP COLUMN` or `ALTER TABLE` trigger a SQLite backup into
`<data_dir>/backups/` before applying.

## D9 — Body limits

A pure-ASGI middleware rejects declared `Content-Length` above the JSON or
upload limit with `413 TOO_LARGE`.  Upload handlers additionally re-check the
actual byte length after reading, so a lying `Content-Length` cannot bypass the
limit.

## D10 — Cursor signing secret

`cursor_secret` may be supplied as hex in configuration.  Otherwise a 32-byte
secret is generated once at `<data_dir>/secret.key` with mode `0600`.  Cursors
carry the ordering key plus the query scope and are rejected with
`422 INVALID_INPUT` when the HMAC or the scope does not match.

## D11 — GPU status permission

`GET /v1/gpu` nulls `active_job_id` when the caller cannot read that job's
project, as required by `docs/API_SPEC.md`.

## D12 — Session revocation

Sessions are stored as SHA-256 digests with an expiry timestamp and the digest
of the credential that created them.  Resolving a session re-checks
`principals.active` and the current `token_sha256`, so token rotation or
principal removal invalidates existing sessions on the next request.
`DELETE /v1/session` is cookie-only; Bearer returns `403`.

## D13 — Startup order

The ASGI lifespan follows `docs/GPU_LIFECYCLE.md`: create the data directory,
`runtime.start()` (host lock, managed-unit reclaim, NVML reconcile), then
`container.start()` (migrations, catalog sync, staging reconciliation,
`INTERRUPTED/RESTARTED`, slot release), then the dispatcher.  If
`runtime.start()` fails, the process continues in a degraded CPU-only mode and
the dispatcher blocks every GPU claim until a restart passes startup
reconciliation.  A second Core is refused by the host `flock`; its degraded
dispatcher still serves CPU/mock work and read endpoints.

## D14 — Job artifact ownership

Artifact bytes are placed by `ObjectStore` before the success CAS, and the DB
rows (job state, assets, parents, tags, inspections, slot release) are written
in one transaction.  If the CAS loses to a concurrent cancel, the placed files
are discarded and the job terminates `CANCELLED` with zero artifacts.
Tombstoned assets remain referenced by a `SUCCEEDED` job for provenance, as
`Job.artifact_ids` must stay non-empty; their endpoints return 404 and physical
GC is deferred.

## D15 — Upstream `interrupted` code

`docs/BACKEND_SPEC.md` describes `failed/error.code=interrupted` for the Stable
Audio adapter, but `ErrorCode` in `contracts/schemas/types.json` does not define
`interrupted`.  The contract is authoritative: the adapter raises
`RuntimeFault("UPSTREAM_ERROR", "The upstream job was interrupted")` so the job
record stays schema-valid and the distinction survives in the sanitised
message.  Adding the code requires the contract change procedure.

## D16 — MCP `submit_job` argument shape

`docs/MCP_SPEC.md` says `submit_job` accepts the `JobSubmit` fields, so the
canonical argument is `model: {id, version}`.  The tool also accepts the flat
`model_id`/`model_version` aliases for compatibility, rejects mixing both, and
still requires `project_id`, `parameters` and `idempotency_key`.

## D17 — Same-origin web serving

`create_app` serves the built client from `web/dist` when present (override:
`CREATION_WEB_DIST`).  API routes are registered first, `/v1` never falls back
to the SPA and keeps the JSON error envelope, and unknown static paths fall back
to `index.html` for client-side routing.  In production the same origin is
either this process or a static reverse proxy in front of it.

## D18 — Data-root lifetime exclusion

A Core process holds an exclusive `flock` on `<data_dir>/studio.lock` from
before migrations until shutdown.  A second Core on the same data root refuses
to start and never touches the store (no recovery, no slot release, no API).
The GPU host lock is separate, so a different data root can still serve
CPU/mock work when GPU ownership is unavailable.

## D19 — One deadline and cancellation ordering

The job deadline is computed once at claim and shared by preparation,
admission, execution, validation, artifact collection and the success CAS.  A
persisted cancel intent wins over a simultaneous deadline; a timeout never
overwrites `CANCELLING`.  `CLEANUP_UNVERIFIED` is the only failure that may
override a cancel intent, and it keeps the slot assigned while the GPU is
quarantined.

## D20 — Immutable queued snapshot

A queued job carries a fingerprint of the model document, backend settings and
runtime profile that affect execution.  At claim the fingerprint is recomputed;
a mismatch or an unavailable model terminates `MODEL_UNAVAILABLE` before any
inference call.  Unrelated configuration changes do not block the job.

## D21 — Verified bytes and physical reclamation

Generated and imported bytes are validated from a Core-owned copy before any
DB row is committed; adapter metadata cannot override Core-derived inspection
values.  Uploads are read under a byte cap and streamed to an isolated file.
Deletion tombstones the row, keeps provenance, removes preview references, and
reclaims the object file after in-flight streams finish, retrying on restart.
The earlier "GC deferred" note was wrong; `ASSET_SPEC.md` remains the
authority.

## D22 — Backend/profile ownership binding

Each enabled GPU backend has exactly one dedicated managed unit, device UUID
and loopback endpoint.  Runtime validates the mapping at startup and refuses
incomplete/duplicate bindings; it never stops an unassigned unit.  The Stable
Audio adapter exposes its configured binding for this validation.

## D23 — MCP model reference

`submit_job` publishes a mutually exclusive model reference: either
`model: {id, version}` or the `model_id` + `model_version` pair, one of them
required.  `inspect_asset` selects the first PNG preview by content/MIME
(including `kind="waveform"`) within the 512 KiB cap.

## D24 — Managed cold start and dynamic diagnostics

A configured/installed/ready model with a dedicated managed unit may be
accepted while the unit is stopped.  Offline health is not a permanent
downgrade when the adapter proves it can cold-start (enabled, dedicated
unit/endpoint, readable credentials, pinned revision); Runtime starts the unit
at execution and the adapter then performs the authenticated health, cache and
revision checks before load.  Health/observed-schema refreshes update the
public catalogue but not the registration-time execution digest, so a queued
job survives a dynamic `maximum`/`default` change while a genuine definition
change still invalidates it.  Missing credentials, a disabled backend or a
binding mismatch are rejected before any unit action.

## D25 — Withdrawn execution admission

If the latest sample invalidates the admission decision between `admit` and
`execute`, Runtime raises an internal `AdmissionWithdrawn` (a `RuntimeFault`
with `wait_reason`) before starting or reusing a worker.  Core requeues the job
with that wait reason; no unit, load or adapter call occurs.  The public error
enum is unchanged.

## D26 — Stop attribution

A stop is verified only when the unit is explicitly inactive, the recursive
cgroup is empty, and residual compute is either absent or provably disjoint
from the PIDs attributed before the stop.  A failed or empty-while-active
pre-stop cgroup read is not proof; surviving compute then yields
`CLEANUP_UNVERIFIED` and quarantine.  Startup reclaim and multiple units follow
the same rule and never signal an unrelated PID.

## D27 — Shared capacity reservation

Object placement, upload intake, private input copies and collection reserve
bytes atomically against `store_bytes - reserve_bytes`, counting objects,
quarantine, staging and incoming.  Reserved bytes are materialised as they are
written, so concurrent writers cannot pass the same quota check; over-cap is
`DISK_FULL`/503 with no partial file.  Reservations are released on success,
error, discard, disconnect, staging cleanup and restart recovery.

## D28 — Legacy queued rows

Rows from before `0003_job_execution_snapshot.sql` keep the `model_digest`
frozen at acceptance.  At claim Core compares that digest with the current
definition; only a match may backfill the current execution snapshot, and the
plan always keeps the stored `model_json`.  A mismatch, unavailable model or
unavailable backend fails closed with `MODEL_UNAVAILABLE` and is never
backfilled.  The old backend settings are unknowable; a matching model digest
is the only evidence that adopting today's settings is equivalent.  Otherwise
the user must resubmit with a fresh idempotency key.

## D29 — Session scope

`GET /v1/session` enforces the declared `session` scope: an operator cookie or
a bearer with that scope returns 200, an authenticated principal without it
returns 403, and missing/invalid authentication returns 401.  `DELETE` keeps
its cookie-only 403.  This makes the documented 403 reachable without changing
the contract.

## D30 — Safe provenance audit

An unknown adapter-provided parent path is recorded with a safe reason, the
artifact role and ordinal; the raw path is never retained.  Known in-result
parents and same-project input links keep their normal provenance.

## D31 — Bounded HTTP readiness

A managed unit start only proves the process was asked to start.  The Stable
Audio adapter waits for its authenticated `/health` + `/models` probe inside a
`readiness_seconds` window (default 5 s), further bounded by the claim deadline
minus a safety margin and cancellable by the job.  Only transport refusals are
retried; missing credentials, 401/403 and a reachable-but-degraded service fail
immediately.  Exactly one `/models/load` and one generate POST follow readiness;
an uncertain generate acknowledgement is never retried.

## D32 — One GPU identity and binding preflight

Studio owns one GPU: the runtime global `device_uuid`, the host lock, the NVML
observer and every GPU binding must name the same device.  Core validates the
unit/device/endpoint tuple and loopback endpoint before any HTTP or unit action;
Runtime re-checks the identity and endpoint policy at start and per GPU plan.
A rejected configuration marks the GPU backends invalid, never probes them and
keeps the CPU control plane serving.

## D33 — Fresh stop attribution

Historical known PIDs are not a substitute for a complete observation of the
stop being attempted.  The pre-stop cgroup freshness flag is reset before every
stop; a failed or empty-while-active read is incomplete.  Residual compute is
excused only when this stop's observation was complete and the residual is
disjoint from all known PIDs; otherwise the worker is quarantined.

## D34 — Exact capacity across temp and rename

A written temp byte remains reserved until its final rename succeeds; `usage()`
counts settled objects, intake, staging and quarantine, while `reserved_bytes`
counts placement/input temps.  The invariant `usage() + reserved_bytes <=
store_bytes - reserve_bytes` holds across a concurrent scan, rename, worker
staging and mixed upload/generation.  Upload intake keeps its stable name and is
materialised per frame.

## D35 — SQLITE_BUSY and the claim deadline

Publication bounds SQLite's busy timeout by the remaining claim time (never
above the configured 5 s ceiling).  A busy/locked error after a claim-bounded
wait is the deadline path (`CommitExpired` → `FAILED/TIMEOUT`), even if the
monotonic check is microseconds early; a wait capped by the 5 s ceiling and not
past the deadline remains an ordinary lock failure.  Cancel ordering and the
zero-publication rule are unchanged.

## D36 — PNG palette and corrupt deflate

An indexed (colour type 3) PNG requires a valid `PLTE` before the first IDAT
(length multiple of 3, 1–256 entries and within the bit depth).  A `zlib.error`
from the inflate stream is `InvalidMedia`, so import is 422 and generated output
is `FAILED/ARTIFACT_INVALID`, never 500.  Valid indexed and Adam7 images remain
supported.

## D37 — Capability publication after load

A successful cold load's observed duration maximum/default is published to the
registry immediately by `Container.refresh_catalog()` (called after
`runtime.execute` returns) without a diagnostic `GET /v1/backends`, HTTP probe
or unit action.  REST and MCP read the same document; a request above the
advertised maximum is rejected at submit (422) rather than silently clamped.

## D38 — Missing sample before side effects

A missing or incomplete GPU sample before any unit start/load/run is
`AdmissionWithdrawn("gpu_offline")`; Core requeues the job with that wait reason.
A persistent outage reaches the existing GPU wait deadline and
`RESOURCE_WAIT_EXPIRED`.  Quarantine and `CLEANUP_UNVERIFIED` ordering is
unchanged.

## D39 — Store ownership lease

One `StoreOwnership` flag is activated only after the data-root `flock` is held
and deactivated before it is released.  Every write transaction and every
object/staging placement requires it; a `to_thread` writer that resumes after a
graceful hand-off raises `StoreOwnershipLost` instead of committing into the
next owner's store.  The dispatcher stops scheduling, settles its tasks and
waits (bounded by the cancel grace) for tracked filesystem I/O before the
lifespan releases the lock; a blocked DB publication is aborted by the lease
rather than hanging shutdown.

## D40 — Staging output budget before write

`ObjectStore.new_staging(fence)` registers a process-local write gate for the
fence.  `studio.backends.paths.write_artifact` reserves the bytes against the
shared ledger before writing and raises `DISK_FULL` when
`usage() + reserved_bytes + size` exceeds `store_bytes - reserve_bytes`.
Workers that bypass the helper are still charged by `usage()` and rejected by
collection, but the pre-write guarantee applies to the adapter write boundary.

## D41 — One readiness deadline

A managed cold start uses one monotonic readiness deadline for every GET and
for the load decision.  Each request is bounded by
`min(request_timeout_seconds, remaining)` (never the configured timeout after
expiry); only a connection refusal before any response is retried.  An explicit
`/health` non-200 answer is preserved and `/models` is not requested; a late
response is `expired` and never reaches load or generate.

## D42 — Qualified capability

The Stable Audio adapter advertises the observed duration bound only while
`qualified` is true: a successful load or a fully `ok` authenticated probe.
A failed load clears and keeps it false; a failed generation does not revoke a
successful load.  The dispatcher refreshes the registry in a `finally` around
`runtime.execute`, so REST/MCP publish the qualified bound even when the first
generation fails.

## D43 — CPU lanes independent of GPU state

Only a GPU fence owns the managed worker and the GPU slot.  `RuntimeService`
`finish`/`cancel` bypass the GPU lock for CPU/remote fences, and the dispatcher
schedules CPU/remote lanes synchronously while cancellation handlers and the
GPU gate/lane run in background tasks.  A held GPU stop or slow observation
therefore cannot delay CPU claim, execution, completion or cancellation; GPU
exclusivity, stop verification and quarantine-before-restart are unchanged.

## D44 — Progress limit per fence

The 1 Hz normal-progress limit is keyed by `(job_id, fence)`, not by stage, so
changing the stage cannot bypass it.  Genuine state transitions remain
immediate.  Markers are cleared on every terminal transition, on a cleared
fence (requeue/restart), on a new claim and after a successful publication, so
a completed or superseded fence retains no history.

## D45 — Commit guard and hand-off

The final ownership check and SQL `COMMIT` run inside one process-wide
`Database.commit_guard()`.  `Container.release_store()` takes the same guard
before deactivating ownership and releasing the data-root flock, and the
dispatcher tracks the success-publication thread.  Shutdown keeps the lock
after the grace timeout until every tracked writer really ends; the next owner
can never acquire the root while an old commit or staging cleanup is running.

## D46 — Native worker spawn boundary

Native adapters start workers through `studio.backends.paths.spawn_worker`.
The staging gate reserves the worker's whole output quota before the child
exists, hides the native tree from `usage()` while the reservation covers it,
sets `RLIMIT_FSIZE` to the quota in a new process group, and kills the group if
the tree grows past it.  A worker that bypasses `spawn_worker` is charged after
the fact and rejected at collection; the helper is the supported boundary.

## D47 — Readiness bounds the whole exchange

One monotonic readiness deadline wraps each GET including the full response
body.  The deadline is checked before every retry and immediately before the
load decision; after expiry no request is started.  Only a connection refusal
before any response is retried; a slow body, read timeout or explicit non-200
is a decision.

## D48 — Probe-local capability

The `service_max_duration` parsed from `/health` is probe-local.  The adapter
publishes it and sets `qualified` together only when that same probe is fully
ok or the corresponding load succeeds.  A failed or degraded probe leaves the
previously qualified bound untouched; `last_health["max_duration"]` is the raw
value of the latest probe, not the advertised bound.

## D49 — Serialised progress markers

Progress-marker expiry, the 1 Hz decision, the write and terminal cleanup share
one RLock inside the SQLite write transaction.  A concurrent job's expiry can
no longer select a marker, lose the writer lock, and delete a marker written by
the owning fence in between.  The lock order is SQLite writer → marker lock.

## D50 — Tick DB waits off the event loop

Wait-deadline expiry, lane claims, quarantine slot release and GPU recovery
audit writes run in tracked worker threads.  A busy SQLite writer defers the
tick (`DB_BUSY`) and retries on the next one instead of aborting it; the
publication deadline path still settles `FAILED/TIMEOUT` with zero assets.

## D51 — Opt-in shared external-compute admission policy

The physical A16 observation on a shared desktop (seven external CUDA
contexts with more than 22 GiB free) showed that unconditional external-context
blocking prevents ordinary desktop use.  The operator selects
`runtime.external_compute_policy`, defaulting to `strict`; existing strict
behaviour, tests and `BLOCKED_EXTERNAL`/`gpu_external` semantics are unchanged.
Explicit `shared` keeps `external_compute_count` as telemetry only, does not
evict a resident worker merely for external appearance, and admits/start/reuses
only with fresh complete evidence, acceptable temperature hysteresis and
`free_mib >= peak_vram_mib + warm_vram_headroom_mib` (full peak even when warm).
`execute` re-applies the same non-bypassable decision immediately before start
or reuse; a collapse returns `AdmissionWithdrawn(gpu_memory)` without unit or
adapter action.  The host lock, single GPU slot, fence ownership, managed-unit
stop/quarantine verification and no-signal rule for external processes remain.
Shared mode does not guarantee hardware exclusivity; it is not selected
implicitly and adds no public API, enum, contract or database migration change.

## D52 — Explicit Stable Audio protocol selection

Stable Audio 3 integration supports two explicitly configured protocols and
never probes or falls back between them.  `protocol: extended` is the default
and freezes the existing fixture contract: `/health` `service_max_duration`,
`POST /models/load`, `artifacts[]` metadata and mandatory upstream `sha256`
verification.  `protocol: native` targets the unmodified pinned Stable Sound
service (service revision `90d1df2`, OpenAPI `0.1.0`, implementation revision
`4007b6f…`, Medium revision `d4d357…`).  Any explicit protocol other than the
exact strings `native` or `extended` is a configuration error: Core settings
loading raises `ConfigError` before `Container` creation, `Runtime.start()`,
HTTP client construction, HTTP communication or unit actions; direct adapter
construction also fails before creating a client.

Native qualification reads its finite `service_max_duration` only from the
matched, authenticated `GET /models` entry and requires model/repo/revision/
implementation-revision pins, `cached: true` and `cuda_available: true`.
Probe-local publication and readiness deadline/retry rules are unchanged.
Native `load()` sends no `POST /models/load`; the upstream loads lazily in the
generation job, so Studio `LOADING` is unit start plus readiness proof and
Studio `RUNNING` begins before one `POST /audio/generate`.  Native progress maps
`queued` to `submitted`/0%, `running` stages `loading`/`sampling`/`saving` to
sanitised `RUNNING` stages, computes `sampling` percent from
`completed_steps / effective steps`, and keeps `cancelling` running until a
terminal state.  A lost acknowledgement stays `UPSTREAM_UNKNOWN` after exactly
one POST; 404 or other errors never switch protocol or call `/models/load`.

Native collection correlates the succeeded job id, effective parameters and
upstream-resolved seed, then validates the documented `Artifact` metadata,
matching model/repository/revision/implementation revision, exact requested
`files[]` formats, positive declared bytes within the cap and actual downloaded
length, plus independent WAV/OGG validation and fixed-path downloads.  Native
has no upstream digest: it records local SHA-256 provenance with inspection
metadata `digest_source: "local_sha256"` and
`upstream_sha256_verified: false`.  Extended keeps strict upstream SHA-256
verification.  Closed cancellation waits for `GET /jobs/{id}` terminal proof
within its bounded window or returns `CLEANUP_UNVERIFIED`, leaving unit
verification to Runtime.  No public API, schema, enum, database migration or
GPU-policy change is introduced.

## D53 — Native prompt normalization and bounded artifact transfer

The pinned native `GenerateRequest` strips leading/trailing whitespace
(`str_strip_whitespace=True`, length bounds applied after stripping).  Native
`prompt` is normalized by the same rule before the generation POST, metadata
correlation and effective-parameter/provenance publication; a whitespace-only
prompt is `INVALID_INPUT` before any generation POST, any upstream prompt
change is `ARTIFACT_INVALID`, and extended prompt behaviour is unchanged.
Asset prompt provenance follows the adapter's effective parameters (with the
existing fallback when absent), keeping the normalized prompt and resolved
seed consistent across REST and MCP.

Both protocols download artifacts through one bounded streaming path.  The
configured `max_artifact_bytes`, declared metadata bytes and a valid
`Content-Length` bound received bytes while streaming; abnormal/duplicate
`Content-Length`, compressed responses (no unbounded decompression), unknown
length over-cap bodies, truncation and mid-stream errors fail closed, close
the response, and never leave staging, object rows or capacity reservations.
WAV/OGG validation, all-or-nothing writes, extended upstream SHA-256 checks and
the no-retry rule for uncertain generation POSTs are retained.
