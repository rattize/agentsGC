# Specification change proposal A16-D02 — native Stable Audio protocol

- **Status**: Approved — maintainer approval recorded 2026-12-26 (c8581bc proposal)
- **Topic**: `a16-d02-native-stable-audio`
- **Base**: `2446b719bc36e9304eb13e1e88b485cd0fe898cf`
  (`fix/recheck-ddfcf78`), amended proposal after maintainer review: Core
  `protocol` config validation and zero-action startup-rejection acceptance
  added; all other proposal content retained.
- **Finding**: [`FINDINGS.md`](FINDINGS.md) A16-D02; original specification:
  [`docs/BACKEND_SPEC.md`](../../docs/BACKEND_SPEC.md)
- **Process**: Stop at the approval gate.  The current extended protocol,
  contracts and tests remain unchanged until this proposal is approved.
  Approval is followed by the contract/docs/fixture change, implementation,
  full offline software gate, and a separately committed real-hardware
  acceptance using an isolated unmodified service instance.

## 1. Problem and inspected facts

The original `BACKEND_SPEC` describes the native Stable Sound service API.
The later adapter added an **extended fixture protocol** (`POST /models/load`,
`service_max_duration` in `/health`, and `artifacts[]` metadata entries with an
upstream-declared `sha256`) and tested only that protocol.  The independent
recheck confirmed that the unmodified service differs from the adapter at all
three points.

Read-only inspection of the existing service at source revision
`90d1df244e613a47acd01950eac78fb506695f72` (OpenAPI `0.1.0`, upstream
`UPSTREAM_REVISION = 4007b6f2987bcb760626c2b4ae3e3541753984e9`) established:

- Native `GET /health` returns `status`, `cuda_available`,
  `default_model_cached`, `loaded_model`; it has no `service_max_duration`.
- Native authenticated `GET /models` returns top-level
  `default_model`, `implementation_revision`, `idle_unload_seconds`, and
  `models[]` entries with `id`, `repo`, `revision`, `use`,
  `official_max_duration`, `service_max_duration`, `cached`, `loaded`.
- Native OpenAPI has no `POST /models/load`.  Model loading is **lazy** inside
  the first accepted `/audio/generate` job (`jobs.py`), whose status goes
  `queued` → `running` (`loading` → `sampling` → `saving`) → `succeeded`,
  with `completed_steps` and the loaded model metrics recorded in the artifact.
- Native succeeded `Job` and `GET /artifacts/{artifact_id}/metadata` return the
  native `Artifact` object: `artifact_id`, `model`, `model_repo`,
  `model_revision`, `implementation_revision`, `parameters`, `duration_seconds`,
  `sample_rate`, `channels`, peak/metric fields, and `files[]` entries
  `{format, path, download_url, bytes}`.  There is no `artifacts[]` array and
  no upstream `sha256`.
- Native artifact download is `GET /artifacts/{artifact_id}?format=wav|ogg`;
  `path` and `download_url` are not followed.  Cancellation is
  `POST /jobs/{job_id}/cancel` followed by terminal status confirmation via
  `GET /jobs/{job_id}`.  The native service checks cancellation between safe
  points; it cannot interrupt the synchronous model-load call itself.

The live `/openapi.json` of the running pinned service was captured read-only
(no credentials): SHA-256
`4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db`.
It is not yet committed; after approval it becomes the native fixture source.

## 2. Proposed supported protocols and revision pins

Two protocols remain available through the Studio-owned adapter, selected
explicitly by operator configuration and never by response probing/fallback:

```yaml
backends:
  stable-audio:
    type: http
    driver: stable-audio
    protocol: native          # native | extended; default: extended
    model: medium
    model_repo: stabilityai/stable-audio-3-medium
    model_revision: d4d3579395a8ac0df4ab13b5b1d7138ce7290f81
    implementation_revision: 4007b6f2987bcb760626c2b4ae3e3541753984e9
```

- **`protocol: extended`** (default): the existing fixture protocol is frozen
  unchanged.  It keeps `GET /health` `service_max_duration`,
  `POST /models/load`, `artifacts[]` metadata, and mandatory verification of
  the upstream-declared `sha256`.  Every existing assertion and test remains
  unchanged.  The default stays `extended` so no existing configuration
  silently switches from upstream-digest verification to native local-hash
  provenance.
- **`protocol: native`** (explicit opt-in): supports the unmodified pinned
  Stable Sound service API.  The supported service repository revision is
  `90d1df244e613a47acd01950eac78fb506695f72` (OpenAPI `0.1.0`), with
  `implementation_revision` `4007b6f2987bcb760626c2b4ae3e3541753984e9`.
  The `medium` model pin is `stabilityai/stable-audio-3-medium` at
  `d4d3579395a8ac0df4ab13b5b1d7138ce7290f81`.
- **Invalid/unknown `protocol` is a configuration error**: Core configuration
  validation (`studio/core/config.py`) rejects any configured Stable Audio
  backend whose explicit `protocol` value is not exactly `native` or `extended`
  (including empty, non-string, wrong-case, whitespace-padded or unknown
  values).  This raises `ConfigError` during configuration loading, before the
  `Container` is created and before `Runtime.start()` can run.  No HTTP client
  is constructed, no upstream HTTP request is made, and no unit start/stop or
  Runtime lifecycle action is performed.  As defense in depth, constructing
  `StableAudioAdapter` directly with an invalid protocol also fails before
  creating any client.  No new error code, public API field, DB migration, or
  public contract change is introduced.
- Native qualification requires configured `model`, `model_repo`,
  `model_revision` and `implementation_revision`; missing or mismatched pins
  are degraded/unqualified and fail `load()` with `MODEL_UNAVAILABLE` before any
  generation POST.  Extended keeps its existing optional-field behavior
  because its retained fixture does not publish an implementation revision.
- `service_max_duration` remains an optional local ceiling/fallback cap in
  configuration.  For native, the observed service bound is read **only** from
  the matched, fully authenticated `GET /models` entry; `GET /health` is not a
  source of bounds.

## 3. Native probe, qualification and publication

`StableAudioAdapter.health()` and native `load()` use the same bounded probes
and existing monotonic-deadline/retry rules (one deadline per readiness attempt,
only pre-response connection refusal retried, zero-window one-probe rule,
cancellable sleeps, no retry after explicit non-200/read timeout/expired
body).  Native probe checks:

1. `GET /health` is HTTP 200 JSON with acceptable `status` (`ok`/`healthy`/
   `ready`) and `cuda_available: true`.
2. Authenticated `GET /models` is HTTP 200 JSON with a non-empty `models`
   list.  The matched entry must have configured `model` equal to `id`
   (exact identity), configured `model_repo` equal to `repo`, pinned
   `revision`, `cached: true`, and a populated finite
   `service_max_duration` in `[0.5, 600]`; invalid, missing, boolean or
   non-finite bounds are degraded.
3. Top-level `implementation_revision` matches the pinned
   `implementation_revision`.
4. Any malformed/401/403/degraded catalogue, missing field, mismatch or
   invalid bound produces `degraded` (or `offline` for transport failure), never
   a qualified bound.  A `health()` fully `ok` probe publishes the matched
   catalogue bound together with `qualified=True`.  A native `load()` attempt
   clears `qualified` first and publishes the bound observed by that attempt
   only after a fully `ok` readiness probe; a failed/degraded probe never
   replaces an earlier qualified bound, matching existing probe-local
   publication tests.

Native `load()` **does not send `POST /models/load`** and does not claim that
the model was loaded.  Its `Adapter.load` contract is the readiness and
qualification gate (dedicated unit start, authenticated health/catalogue proof,
duration bound qualification).  Actual native model loading is lazy inside the
upstream generation job during `Adapter.run`.  Runtime still owns and starts
the dedicated unit, holds the GPU slot/fences, and applies the same
`plan.timeout_seconds` deadline across load and run.  Studio progress semantics:

- Studio `LOADING` phase = managed unit start + native readiness probe.
- Studio `RUNNING` starts before one `POST /audio/generate`; native job
  `queued` maps to `submitted`/0%, `running` stages `loading`, `sampling`,
  `saving` map to sanitized `RUNNING` progress stages; `sampling` percent is
  computed from `completed_steps / effective steps` (native has no
  `total_steps`); `cancelling` remains a running poll state until terminal.
- Terminal `succeeded` collects artifacts; `failed`/`cancelled` map to the
  existing sanitized faults; `interrupted` remains `UPSTREAM_ERROR` with the
  existing fixed message.

No uncertain `/audio/generate` acknowledgement is retried; it remains
`UPSTREAM_UNKNOWN` after exactly one POST.  A 404 or any other upstream error
never triggers a fallback protocol or a `/models/load` attempt.

## 4. Native collection, validation and digest distinction

For native a succeeded job is matched to the submitted request and metadata:
`job_id` must match; `parameters` must match the effective request (model,
mode, prompt, clamped duration, steps, ogg, and resolved seed).  `GET
/artifacts/{artifact_id}/metadata` must return the documented native `Artifact`
with `artifact_id == job_id`, matching `model`/`model_repo`/`model_revision`/
`implementation_revision`, matching parameters/seed, and a `files[]` list that
contains exactly the requested formats (`wav`, plus `ogg` when requested),
without duplicates/unknown formats.  Required native fields are type-checked;
`path` and `download_url` are never followed.  Each file's declared `bytes`
must equal the actual downloaded byte count and be positive within the
existing size cap.  Downloads use only the fixed path and `?format=`;
independent WAV/PCM16 and Ogg/Vorbis validation, content-type checks (when
present), size cap, staging isolation and all-or-nothing writes are retained.

**Approved distinction:**

- **Extended protocol** keeps strict upstream digest checking: the metadata
  `sha256` is mandatory and must equal the local hash of the downloaded bytes;
  missing/mismatched digest remains `ARTIFACT_INVALID`.  Existing regression
  assertions are untouched.
- **Native protocol** has no upstream-declared digest.  It validates the
  declared byte count and independently parses media, then computes and records
  local SHA-256 provenance from the actual downloaded bytes.  Native artifact
  inspection metadata explicitly marks
  `digest_source: "local_sha256"` and `upstream_sha256_verified: false`; no
  upstream digest verification is claimed.  If an operator requires upstream
  integrity evidence, that is a separate authorized compatible-service
  revision with its own declared digest protocol, not a silent extension of
  native.

Native cancellation: `POST /jobs/{id}/cancel` then `GET /jobs/{id}` terminal
confirmation within the existing bounded cancel window; if unconfirmed or
timed out, return `CLEANUP_UNVERIFIED` so Runtime stops/verifies only the
dedicated unit (never an external PID).  Native lazy load may not be
interruptible until the upstream job reaches the next safe point; the adapter
still never fabricates cancellation proof.

## 5. Impact checklist

| Area | Change |
|---|---|
| Public API/contracts/schemas/enums/MCP | None. No new fields, states, error codes or migrations. |
| Core/config validation | Required for `protocol` validation only. `studio/core/config.py` rejects an unknown/invalid Stable Audio `protocol` with `ConfigError` during settings loading, before `Container`/`Runtime.start()`. Add Core config/real-app startup regression tests. No Core dispatch, registry, job, storage or API changes. |
| Runtime | None expected. Adapter implements native semantics inside the existing frozen `Adapter` protocol; Runtime deadline, ownership, cleanup and shared/strict policy remain unchanged. |
| DB/migrations | None. |
| Backend config/docs | Add `protocol: native \| extended` (default `extended`) and native `implementation_revision` pin; document exact pinned service revision/protocol; update `docs/BACKEND_SPEC.md`, `docs/ACCEPTANCE_TESTS.md` A15/A16 wording, `docs/DECISIONS.md` (new D52), `ops/stable-audio/README.md` and both config examples. Examples select `protocol: native` explicitly. |
| Studio adapter | `studio/backends/stable_audio/__init__.py`: protocol selection, native probe/qualification, lazy-load semantics, native progress/collection/metadata validation, local-hash provenance; retain extended code path and all existing assertions. Invalid protocol also rejected before client creation when constructed directly. |
| Fixtures/tests | Add native OpenAPI fixture from pinned live service and response fixtures; add independent native tests (`protocol`, 401, missing/bad bounds, revision/implementation mismatch, invalid metadata, malformed media, bytes mismatch, timeout, lost/uncertain acknowledgements, cancel, no `/models/load`, no fallback, lazy-load progress, local provenance, strict extended regressions). Add Core config tests and a real-app startup test with unknown `protocol` asserting `ConfigError`, zero outbound HTTP requests/client creation, zero unit start/stop calls, and zero `Runtime.start()` calls. Preserve existing extended fixture/tests. No synthetic endpoint substitution for real native acceptance. |
| Acceptance | Separate operator run against an isolated dedicated **unmodified** supported service instance, existing model cache, `external_compute_policy: shared`, no shims: real REST and real MCP generation, warm reuse, idle unload, cancellation, startup/recovery, external workloads preserved, existing Stable Sound/ComfyUI untouched. Implementation and evidence committed separately. |

**Mandatory startup-rejection acceptance condition:** a real-application
startup test with an unknown `protocol` value must fail with `ConfigError`
before `Runtime.start()` is invoked, proving by instrumentation that outbound
HTTP communication/client creation is zero, managed-unit starts are zero, and
managed-unit stops are zero.  This condition applies to both the software gate
and the acceptance record.

## 6. Out of scope / separate follow-up

Irodori, Kimodo and TRELLIS.2 model adapters are not modified or integrated
here.  They require separate dependency environments, input/output formats,
validation and acceptance plans and will be prepared as a separate follow-up
after this native Stable Audio interoperability change.

## 7. Decisions requested

1. Approve explicit `protocol: native | extended`, with `extended` retained as
   the default and `native` pinned to service revision `90d1df2`, model
   revision `d4d357…`, and `implementation_revision: 4007b6…` (required for
   native qualification).  Approve Core configuration validation that rejects
   an unknown/invalid `protocol` with `ConfigError` before `Runtime.start()`;
   the real-app startup regression must prove zero HTTP communication, zero
   unit starts/stops and zero `Runtime.start()` calls for that rejection.
2. Approve native duration qualification solely from the matched authenticated
   `/models` entry, with probe-local publication and existing readiness rules.
3. Approve native lazy-load semantics: no `/models/load`, `load()` is a
   readiness/qualification gate, actual load happens inside the generation job
   under the existing Runtime deadline/fences/cancellation, with the native
   progress mapping above.
4. Approve the native metadata validation and explicit digest distinction
   (`local_sha256` provenance for native; strict upstream `sha256` verification
   preserved for extended).
5. Approve adding the native OpenAPI/response fixtures and implementation,
   followed by the full offline gate and separately committed real-service
   acceptance.  No external service repository edit is requested or made.

**Approval result**: Approved on 2026-12-26 for the revision `c8581bc`:
Core pre-start protocol validation, Studio native support, retention of the
extended protocol, specification/fixture/regression updates and the full
offline gate.  Real-hardware acceptance remains a separate approval and was
not run in this turn.
