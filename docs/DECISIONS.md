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
