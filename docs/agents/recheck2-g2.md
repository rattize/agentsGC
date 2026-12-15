# Recheck 2f601bc — G2 HTTP readiness and public capability (S01, S06)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{BACKEND_SPEC,API_SPEC,GPU_LIFECYCLE}.md`,
`audit/recheck-2f601bc/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-2f601bc/verify.py`, `docs/DECISIONS.md` D24–D30, and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/backends/stable_audio/`, `ops/stable-audio/`,
`studio/core/dispatch.py`, `studio/core/registry.py`, `tests/backends/`,
`tests/core/test_capability_refresh.py` (new).
Do not edit `studio/app.py`, `studio/core/container.py`, `studio/core/jobs.py`,
`studio/core/{assets,media,db}.py`, `studio/api/`, `studio/runtime/`,
`studio/storage/`, `web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`,
`migrations/`.

## S01 — bounded HTTP readiness after unit start

`systemctl start` returning does not mean the HTTP listener is ready.  A cold
job currently fails on the first connection refusal.

- Add a configurable readiness window (for example
  `readiness_seconds`, default 5.0) to `StableAudioAdapter`.  `load()` must
  retry only the readiness probe (`/health` + `/models`) for transient
  transport/offline failures, bounded by
  `min(readiness_seconds, max(0, plan.timeout_seconds - safety_margin))`.
  The retry must be cancellable (`asyncio.sleep`) and must not exceed the claim
  deadline.
- Credentials missing/malformed and an explicit 401/403 must fail immediately
  with `MODEL_UNAVAILABLE` (no retry, no generation POST).  A reachable but
  degraded service (empty catalogue, uncached model, revision mismatch, CUDA
  false) fails after the readiness decision, not by retrying forever.
- On readiness, perform exactly one `POST /models/load` and then generate.  A
  lost generate response stays `UPSTREAM_UNKNOWN` and is never retried.
- Persistent refusal/stop must end `MODEL_UNAVAILABLE` (or the documented
  public code) with zero generation POSTs, and Runtime must reclaim the owned
  worker.  Cancellation during readiness must stop cleanly.
- Existing backend tests must stay fast: set readiness to 0 in the shared test
  fixture where a test deliberately uses an unreachable transport, and add
  explicit delayed/persistent tests.  Do not weaken existing assertions.

Regressions (MockTransport, no network): first `/health` refused then ready →
start 1, load 1, generate 1, WAV; persistent refusal → zero generate and
worker reclaimed; 401 → zero generate; cancel during readiness; lost POST
still one POST.

## S06 — propagate the successful load's observed capability

After a successful cold load, `StableAudioAdapter` records the observed
duration maximum, but the registry still advertises the startup value until a
diagnostic `GET /v1/backends`.

- After `runtime.execute` returns in `Dispatcher._execute_inner`, call the new
  `Container.refresh_catalog()` (G1 adds it) before collection/publication.
  It must not perform HTTP or unit actions; it refreshes the registry from the
  adapters' current `describe()` and the adapter's `last_health`.
- REST `GET /v1/models/...` must immediately advertise the observed maximum and
  a default within it; a request above the advertised maximum must be rejected
  at submit (422) rather than silently clamped by the adapter.  MCP reads the
  same REST document.
- Do not require a diagnostic `/v1/backends` call to see the update.
- If `refresh_catalog` is absent on the branch, report the interface; do not
  edit `studio/core/container.py`.

Regression (real Core + adapter + fake unit + MockTransport): observed max 3;
first 1s job succeeds; REST max/default become 3/3; a 4s submit is 422 with
zero upstream generate for that request; no `/v1/backends` call.

## Verification

`uv run pytest tests/backends tests/core -q` and `uv run pytest -q` must pass.
Commit on `fix/g2-capability`.  Report base/HEAD, files, commands, pass/fail,
finding evidence, the readiness config key/default, and the exact
`refresh_catalog` call contract.
