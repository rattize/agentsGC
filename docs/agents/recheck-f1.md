# Recheck F1 — managed cold start and binding validation (R01, R02)

Work only in the assigned worktree. Read `AGENTS.md`, `docs/{TASKS,IMPLEMENTATION_PLAN,ACCEPTANCE_TESTS,GPU_LIFECYCLE,BACKEND_SPEC,API_SPEC}.md`,
`audit/recheck-58e1d50/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`, `audit/recheck-58e1d50/verify.py`, and the previous remediation record `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/app.py`, `studio/core/{container,registry,jobs}.py`,
`studio/api/catalog.py`, `studio/backends/stable_audio/__init__.py`,
`config/managed.example.yaml`, `ops/stable-audio/`, `tests/core/`, `tests/backends/`.
Do not edit `studio/runtime/`, `studio/storage/`, `studio/core/{assets,dispatch,media,db}.py`,
`studio/api/{assets,errors}.py`, `web/`, `mcp/`, `contracts/`, `audit/`, or `docs/`.

## R01 — managed Stable Audio cold start

The valid cold state is: a configured/installed/ready model whose dedicated
managed unit is currently stopped.  It must be accepted (202), start exactly
that unit, then perform an authenticated health/revision/cache check before
load, generate a WAV and publish it.  A second job after idle must cold-start
again.

Required behavior:

1. Do not permanently downgrade a configured-ready GPU model merely because
   the backend is unreachable while its dedicated unit is stopped.  Add an
   explicit adapter signal (for example `cold_start_ready`) that proves the
   backend is enabled, has a dedicated unit/endpoint, has readable
   credentials and a pinned model/revision.  Offline + cold-start-ready keeps
   `availability: ready`; offline without that proof (missing credentials,
   disabled, no unit) becomes `unhealthy`.  `degraded` (reachable but missing
   cache/revision/CUDA) becomes `unhealthy`.
2. Runtime already starts the unit on execute.  Do not start a unit from
   `describe()`/`health()`/catalogue reads.  Core must not perform any unit
   action; it only decides whether submission is allowed.
3. After a health probe recovers, refresh the registry so `/v1/models`,
   `/v1/models/{id}/{version}`, submit and MCP see the current availability
   and current capability schema.  `GET /v1/backends` must apply the health it
   observed to the registry; a later `/v1/models`/submit must not stay stale.
4. Keep the execution snapshot stable: add an execution document/digest that
   is captured at registration and not changed by dynamic health/observed
   capability refresh.  A queued job must not be invalidated by a health-driven
   `maximum`/`default` change.  A genuine definition change still changes the
   digest.
5. Stable Audio `describe()` must advertise a schema whose `default` is within
   `[minimum, maximum]`; clamp the default when the observed service limit is
   smaller.  REST and MCP must expose the same bound/default (MCP reads REST).
6. Reject a submit that cannot possibly cold-start (credentials missing,
   backend disabled, no dedicated binding) with 503, not a job that fails later.
   A transient stopped unit is not such a rejection.

Regressions must cover, through the real Core + StableAudioAdapter + a fake
unit + `httpx.MockTransport` (model-free, no real service):

- stopped unit: model stays `ready`, submit 202, one unit start, health/auth/
  cache/revision checked before load, WAV published;
- idle/cold start again: a second job starts the unit again;
- missing/invalid credentials: 503 and zero unit starts;
- recovered fixture: `/v1/backends` ok then model ready, submit 202 and job
  succeeds; observed max 3 appears in REST schema and default <= 3;
- genuinely degraded health (empty catalogue, uncached, revision mismatch):
  model unhealthy and submit 503;
- no unit start/stop from `describe`, `health`, catalogue or startup health.

## R02 — reject binding mismatches before any unit action

- `Container.validate_backend_bindings()` must compare the adapter's declared
  `unit` as well as `device_uuid` and `base_url` against the configured
  runtime binding.  Record the invalid backend ids instead of only raising.
- The ASGI lifespan must validate first.  On any mismatch, do not call
  `Runtime.start()` (so no start, stop, reclaim or cgroup query), do not call
  the invalid adapter's `health()`/HTTP client, and mark that backend's models
  unavailable without a network probe.  The CPU control plane and other valid
  CPU/mock backends must still serve.
- If validation passes, start Runtime normally and refresh health.
- `GET /v1/backends` must not probe an invalid backend either.

Regression: a config endpoint/unit/UUID mismatch (one field at a time) yields
degraded Runtime, zero fake-unit stop/start calls, zero HTTP requests to the
invalid adapter, CPU `/v1/projects` and mock CPU job still work.  A correct
binding still starts.

## Verification

`uv run pytest tests/core tests/backends -q` and `uv run pytest -q` must pass.
Do not weaken the previous 583-pass suite. Commit on `fix/r1-core` in logical
commits (R01, R02, docs/config). Report base/HEAD, files, commands, pass/fail,
finding evidence, and any interface F2/F3 must honor (execution digest,
cold-start signal, invalid-backend set).
