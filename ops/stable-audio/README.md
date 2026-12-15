# Stable Audio HTTP backend (operator notes)

Creation Studio talks to Stable Audio over HTTP through
`studio/backends/stable_audio/`.  The adapter is **disabled by default** and the
standard test suite never contacts a real service: it drives the adapter through
`httpx.MockTransport` against the non-secret fixture in
[`openapi.fixture.yaml`](openapi.fixture.yaml).

Real generation is **out of scope for this implementation phase**.  A16 is a
separate operator-run hardware gate.  No model weights are downloaded here.

## Keep the existing service untouched

The existing Stable Audio service and repository must remain independently
usable.  Do not point this adapter at the shared instance, do not modify its
configuration, output directory or SQLite database, and do not reuse its token
for Studio.  Older MCP clients must not receive the Studio-dedicated token.

## What the operator must provision

A **dedicated** instance of the same implementation, with:

- a separate loopback port (the example uses `127.0.0.1:8321`);
- a separate bearer token in a file readable only by the Studio service user
  (mode `0600`), never in YAML, environment dumps or logs;
- a separate output directory and a separate SQLite database;
- the model cache mounted **read-only**, containing the pinned repository and
  revision;
- a dedicated systemd unit (for example
  `creation-stable-audio.service`) that Runtime may stop when a cancellation
  cannot be confirmed;
- an upstream idle timeout longer than Studio's idle timeout, so Studio's
  release policy wins;
- enough free VRAM for the measured peak plus the safety margin in
  `docs/GPU_LIFECYCLE.md`.

Record the measured peak only after the dedicated instance has been observed on
the target GPU.  The model is advertised as `ready` only when the configuration
sets `availability: ready` **and** a positive `peak_vram_mib`.  Otherwise it is
`unqualified` (or `disabled` when `enabled: false`).  `availability` is the
operator qualification, not a live probe; use the `last_health` snapshot for
the live result (see below).

## Ownership binding (CS-04)

Each **enabled** backend maps to exactly one dedicated unit, one GPU UUID and
one loopback endpoint.  The existing Stable Audio service must never be that
unit, and two enabled backends must not share a unit, a `device_uuid` or a
`base_url`.

The adapter exposes the binding without performing I/O:

| Configuration key | Property / method | Value |
|---|---|---|
| `backends.<id>` | `adapter.backend_id` | backend slug |
| `unit` | `adapter.unit` | dedicated systemd unit |
| `device_uuid` | `adapter.device_uuid` | pinned GPU UUID |
| `base_url` | `adapter.base_url` | dedicated loopback endpoint |
| all four | `adapter.runtime_binding()` | one mapping with the four values |

Runtime and Core must consume these values at startup:

- reject an enabled backend whose `unit`, `device_uuid` or `base_url` is
  missing, duplicated or shared with another backend (fail closed, do not fall
  back to the primary worker unit);
- route every start/stop for that backend to the dedicated `unit` only;
- require the runtime GPU `device_uuid` to match the backend binding before
  admitting GPU work;
- keep the existing Stable Audio service out of the managed unit list.

The example configuration sets all four keys.  The adapter factory itself does
not start, stop or inspect the unit; that remains Runtime's responsibility.

Core cross-checks the adapter declaration at startup
(`Container.validate_backend_bindings()`): the configured `unit` (from
`runtime.units`/`runtime.backends`) must equal the adapter's declared `unit`, and
the configured `device_uuid`/`endpoint` must equal the declared GPU UUID and
`base_url`.  On any mismatch the complete set of invalid backend ids is
recorded, `Runtime.start()` is **not** called (no start, stop, reclaim or cgroup
query), the invalid adapter is never probed, its models are advertised as
`unhealthy` without a network request, and the CPU control plane keeps serving.
`GET /v1/backends` never probes an invalid backend either.

## Readiness, limits and health (CS-13)

`health()` performs two authenticated reads and never starts inference:

1. `GET /health` must be reachable.  For this GPU-lane model
   `cuda_available` must be `true`; a missing or false flag is `degraded`.
   The observed `service_max_duration` is **probe-local**: it is reported in
   `last_health` but is not published as the advertised bound unless the whole
   probe (health and catalogue) is fully `ok`.
2. `GET /models` must contain the configured `model_repo` with
   `model_revision` and `cached: true`.  An empty list, a missing model, an
   uncached model or a revision mismatch is `degraded`.  A transport failure is
   `offline`.

`load()` uses the same probe and fails closed with `MODEL_UNAVAILABLE` before
`POST /models/load` when the catalogue is empty, the model is uncached or the
revision differs.  `describe()` never performs I/O and advertises
`duration.maximum = min(30, configured service_max_duration, observed
service_max_duration)` while the observed bound is **qualified**; before that it
uses the configured value.  The advertised `duration.default` is clamped into
`[minimum, maximum]`, so a service limit below the contract default (for example
3 s) is published consistently to REST and MCP (MCP reads the REST catalogue).

### HTTP readiness after a unit start

`systemctl start` returning does not mean the HTTP listener accepts
connections: a cold process can be active while it still imports the model.
`load()` therefore waits for the readiness probe (`GET /health` plus
`GET /models`) inside **one monotonic deadline**.

| Configuration key | Default | Meaning |
|---|---|---|
| `readiness_seconds` | `5` | Maximum readiness window; the actual wait is `min(readiness_seconds, max(0, timeout_seconds - 1 s))` |
| `request_timeout_seconds` | `5` | Per-request ceiling; each GET is bounded by `min(request_timeout_seconds, remaining window)` |

The same deadline governs every GET and the load decision:

- each complete exchange — the request **and reading the full response body**
  — is wrapped in `asyncio.timeout(remaining)`, with the per-request timeout
  also capped at `min(request_timeout_seconds, remaining)`.  A server that
  sends headers immediately and then trickles the body therefore ends at the
  window, not at the per-read timeout;
- the deadline is checked immediately before every retry GET and immediately
  before the load decision.  A sleep/backoff that reaches the deadline sends no
  further request, and an already expired window never starts one;
- a response that does not complete inside the deadline is cancelled and is not
  accepted (`expired` in `last_health`); it never reaches `POST /models/load`
  or generation, even when a transport does not enforce the per-request timeout
  itself;
- retries are classified by exception type: only a connection refusal before
  any response (`ConnectError`/`ConnectTimeout`) is a retryable startup wait.  A
  read timeout, protocol error or reset is a decision, not a startup wait;
- the delay between probes is awaited with `asyncio.sleep`, so a cancellation
  during readiness stops cleanly.

**Zero-window rule.** `readiness_seconds: 0` (or a claim deadline with no room
left after the safety margin) performs exactly **one** probe with the ordinary
request timeout, never retries it, and never reaches `POST /models/load` unless
that single probe is complete and ready.  A zero window is therefore safe for a
service that is already listening, and fails closed instead of blocking.

| Observation during readiness | Result |
|---|---|
| transient connection refusal, then an authenticated `ok` probe | exactly one `POST /models/load`, then one generation POST |
| persistent refusal/stop until the window ends | `MODEL_UNAVAILABLE`, zero load and generation POSTs; Runtime stops the owned unit |
| `/health` or `/models` does not complete inside the window (including a trickled body) | `MODEL_UNAVAILABLE`, zero load and generation POSTs; the in-flight exchange is cancelled and a `/health` that consumed the window skips the catalogue GET |
| missing/malformed token file | `MODEL_UNAVAILABLE` before any request |
| reachable service answers `401`/`403` (or any non-200) on `/health` | `MODEL_UNAVAILABLE` immediately, the status is kept, `/models` is **not** sent, no retry, no load POST |
| `/models` fails or is slow after a `200` `/health` | reachable-but-degraded: `MODEL_UNAVAILABLE`, no retry, no load POST |
| reachable but degraded (empty catalogue, uncached, revision mismatch, no CUDA) | decided by the first complete probe, no retry |
| read timeout or cancellation | `MODEL_UNAVAILABLE` / cancellation, no retry, no load or generation POST |

A lost `POST /audio/generate` acknowledgement stays `UPSTREAM_UNKNOWN` and is
never retried; readiness never changes that rule.

### Cold start

A configured/installed/ready model whose dedicated unit is **stopped** is a
valid cold state.  The adapter exposes `cold_start_ready()` as local proof only:
the backend is enabled, has a dedicated `unit` and `base_url`, readable
credentials and a pinned `model_revision`.  It performs no network I/O and never
starts a unit.  Core combines this proof with the probe:

| Declared | Probe | Cold-start proof | Advertised |
|---|---|---|---|
| `ready` | `ok` | any | `ready` |
| `ready` | `offline` | true | `ready` (submit is accepted; Runtime starts the unit once) |
| `ready` | `offline` | false | `unhealthy` (503 before any unit action) |
| `ready` | `degraded` | any | `unhealthy` (503) |
| not `ready` | any | any | unchanged |

A submit that cannot possibly cold-start (disabled backend, missing credentials,
no dedicated unit, invalid binding) is rejected with `503 MODEL_UNAVAILABLE`
instead of accepting a job that fails later.  A transiently stopped unit is not
a rejection.  After `GET /v1/backends` observes a recovered service, the registry
is refreshed so `/v1/models`, submit and MCP see the current availability and
capability schema immediately.

A successful cold `load()` also publishes the capability it observed (for
example `duration.maximum` and a `default` inside it) through Core's registry
refresh before the job's artifacts are collected.  REST `GET /v1/models/...`
and MCP therefore advertise the real bounds immediately, and a later submit
above the advertised maximum is rejected with `422 INVALID_INPUT` instead of
being silently clamped by the adapter.  No diagnostic `GET /v1/backends` is
required for that update.

The observed bound is **qualified** before it is advertised.  The value and the
flag are published together; neither is changed by a probe that did not fully
succeed:

- `qualified` is `false` when the adapter is constructed and at the start of
  every `load()` attempt; a failed `POST /models/load` leaves it `false`, so the
  configured/service bound (30 s) stays advertised even though the probe saw a
  smaller value;
- a successful `POST /models/load` publishes the value observed by the probe
  that preceded it and sets the flag; a later failed generation does **not**
  revoke it, so a load that succeeded keeps publishing the real bound;
- a fully `ok` authenticated `health()` probe (health 200, catalogue 200, CUDA,
  cached and pinned revision) also publishes the observed bound, which keeps the
  recovered-service catalogue refresh working without any load;
- a **failed or degraded** probe (a `503` catalogue, a CUDA/cache/revision
  mismatch, a late or cancelled response) publishes nothing: the previously
  qualified value and flag stay untouched.  A diagnostic `GET /v1/backends`
  that observes `service_max_duration: 20` with a broken catalogue therefore
  keeps advertising the earlier verified bound instead of widening it.

After `health()`/`load()`, `adapter.last_health` is a mapping (or `None`):

| Key | Meaning |
|---|---|
| `status` | `ok`, `degraded` or `offline` |
| `cuda_available` | observed CUDA flag, or `None` |
| `cached` | observed cache flag, or `None` |
| `revision` | observed (or configured) revision |
| `max_duration` | the raw `service_max_duration` this probe observed (`None` when the response did not complete) |
| `model` | matched upstream model name |
| `repo` | matched upstream repository |
| `health_code` | `/health` status code, or `None` when no response arrived |
| `models_code` | `/models` status code, or `None` |
| `expired` | the exchange did not complete inside the readiness deadline |
| `qualified` | `True` only when this snapshot's `max_duration` was published (fully `ok` probe or successful load); `False` on a degraded probe even while `adapter.qualified` still advertises an earlier bound |

Read `adapter.qualified` and `describe()` for the bound in force, and
`last_health` for the raw observation of the latest probe.  Do not infer the
advertised bound from `last_health["max_duration"]` alone: check its
`qualified` flag (or `adapter.qualified`).

Core reads the probe result (via `adapter.health()`/`last_health`) after the
startup probe and applies it to the registry: a genuinely unhealthy model is
downgraded and a recovered one becomes `ready` again without a restart.  The
dynamic refresh never changes the registration-time execution document or its
digest, so a queued job is not invalidated by an observed `maximum`/`default`
change.

## Enabling

1. Copy the `backends.stable-audio` block from
   [`studio.backend.example.yaml`](studio.backend.example.yaml) into the
   protected managed configuration.  `base_url` is required when enabled; if it
   is missing or invalid the adapter constructs no client and the model is
   reported as `unhealthy` rather than accidentally contacting another service.
2. Write the dedicated token to `token_file` with mode `0600`.
3. Set `enabled: true`.
4. Set `installation` to `installed` only after the service is installed.
5. Pin `model_repo` and `model_revision` to the repository and revision present
   in the dedicated read-only cache.
6. Set `availability: ready` and `peak_vram_mib` only after the A16 measurement.
7. Restart Studio so the composition root rebuilds the adapter.  The adapter
   factory itself performs no network I/O.

## Adapter behaviour

| Studio action | Upstream calls |
|---|---|
| `describe` | none (configuration only; never starts inference) |
| `cold_start_ready` | none (enabled/unit/endpoint/credentials/revision only) |
| `health` | `GET /health`, `GET /models` with the bearer token; verifies CUDA, cache, repo and revision |
| `load` | `GET /health`, then `GET /models` only after a `200` health (each complete exchange, body included, is bounded by one monotonic `readiness_seconds` deadline; only a connection refusal is retried), then one `POST /models/load` |
| `run` | exactly one `POST /audio/generate`, then `GET /jobs/{id}` polling |
| collect | `GET /artifacts/{id}/metadata`, then `GET /artifacts/{id}?format=wav` (and `ogg` when requested) |
| `cancel` | `POST /jobs/{id}/cancel`, then `GET /jobs/{id}` confirmation |
| `unload` | `POST /models/unload` (409 is non-fatal) |

Hardening rules implemented by the adapter:

- fixed base URL, redirects disabled, connect timeout 2 s, read timeout 5 s
  (configurable), and the whole run bounded by `plan.timeout_seconds`;
- the request body is JSON with an explicit `Content-Length` and a 16 KiB cap;
- a lost `POST /audio/generate` response maps to `UPSTREAM_UNKNOWN` and is
  **never retried**; the adapter still sends exactly one POST;
- a cold listener that never answers inside `readiness_seconds`, an exchange
  (headers or body) that does not complete inside the deadline, an explicitly
  rejected token (`401`/`403` or any non-200 `/health`, after which `/models`
  is not requested) or a reachable-but-degraded service fails with
  `MODEL_UNAVAILABLE` before any `POST /models/load` or generation POST;
- `409` maps to `UPSTREAM_ERROR`, `429` to `MODEL_UNAVAILABLE`, and upstream
  `400`/`422` to `UPSTREAM_ERROR` (the adapter validates public parameters
  itself, so an upstream rejection is a contract problem, not caller input);
- a job that does not finish within `plan.timeout_seconds` maps to `TIMEOUT`;
- upstream `interrupted` is surfaced as `UPSTREAM_ERROR` with the sanitised
  message `The upstream job was interrupted` (see CS-21 below);
- artifact downloads use only the fixed path and `format` query parameter;
  metadata `path`/`download_url` are ignored;
- WAV is validated as RIFF/WAVE PCM16 with a final `data` chunk whose declared
  size equals the actual bytes; OGG is validated as real Ogg pages (capture
  pattern, segment table, CRC, BOS/EOS and page sequencing), not a header stub;
- the metadata entry must name the requested format, the exact byte count and
  SHA-256, and a compatible media type; missing entries are rejected;
- nothing is written below `plan.staging` until every requested artifact has
  passed validation, so a broken OGG never leaves a partial WAV;
- cancellation that cannot be confirmed raises `CLEANUP_UNVERIFIED` so Runtime
  can stop the dedicated unit and quarantine if recovery is uncertain;
- the token, prompt text, upstream bodies and host paths never appear in logs
  or public error messages.

## Error-code decision (CS-21)

The public `ErrorCode` enum in `contracts/schemas/types.json` has no
`interrupted` value.  The upstream `interrupted` state is therefore mapped to
`UPSTREAM_ERROR` and the distinction is carried only in the sanitised public
message.  Do not emit a lowercase or invented code: Core treats an unknown
fault code as `INTERNAL`.

Core's dispatch whitelist must include `MODEL_UNAVAILABLE` and `INVALID_INPUT`
so an adapter readiness/validation fault reaches the public job error instead
of being rewritten to `INTERNAL`.

## Qualification is an operator gate

The readiness checks above prove only that a configured fixture or service
answers the documented HTTP contract.  Real Stable Audio qualification (A16)
is a separate operator-authorized gate: use a dedicated unit and the existing
read-only cache, record start/reuse/cancellation/failure/idle-unload/profile
switch/cgroup/external-activity/VRAM measurements, and only then set
`availability: ready` and a measured `peak_vram_mib`.  No model weights are
downloaded or installed by this repository or its standard tests.

## Local fixture tests

```sh
uv sync --locked --extra test
uv run pytest tests/backends -q
```

The tests use `httpx.MockTransport`, temporary token files and temporary
staging directories.  No sockets, CUDA, model weights or external network are
used.  The fixture documents the endpoint shapes the adapter is allowed to
call; changing the adapter's upstream assumptions requires updating both the
fixture and the tests.

`tests/backends/test_stable_audio_readiness.py` covers the bounded, cancellable
readiness window (delayed listener, persistent refusal, rejected credentials,
claim deadline, cancellation, a slow `/health` or `/models` crossing the window,
a `401` followed by a catalogue disconnect, a read timeout, the zero-window rule
and the single generation POST), `tests/backends/test_stable_audio_recheck4.py`
drives a real loopback server whose body is trickled after the headers (the
120 ms window ends the exchange, only the expected GETs are issued, a 35 ms
refusal window sends exactly one `/health`) and proves that a degraded probe
cannot replace a qualified bound (including REST and a concurrent probe),
`tests/backends/test_stable_audio_qualification.py` covers the qualified
capability publication (a failed load keeps the configured bound, a successful
retry publishes the observed one, a failed generation does not revoke it), and
`tests/core/test_capability_refresh.py` proves the observed capability reaches
REST/MCP without a diagnostic `GET /v1/backends`.
