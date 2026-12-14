# Remediation W4 — Stable Audio qualification and fixtures

You are the Backends remediation agent. Work only in the assigned worktree.
Read `audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-04, CS-13, CS-21),
`audit/REMEDIATION_PLAN.md` (W4), `audit/TEST_RESULTS.md`,
`docs/{BACKEND_SPEC,ASSET_SPEC,GPU_LIFECYCLE}.md`, and the existing adapter.

Owned paths: `studio/backends/`, `ops/stable-audio/`, `tests/backends/`.

Forbidden: `studio/core/`, `studio/api/`, `studio/storage/`,
`studio/runtime/`, `studio/app.py`, `config/`, `migrations/`, `pyproject.toml`,
`web/`, `mcp/`, `tests/core/`, `tests/runtime/`, `tests/integration/`,
`contracts/`, `audit/`, `docs/`.

## CS-13 — accurate readiness, limits and errors (P1)

1. `health()` must verify the upstream really serves the configured model:
   - `/health` reachable and `cuda_available` true for a GPU profile;
   - `/models` contains the configured repo/revision with `cached: true`;
     empty list, missing model, uncached model or revision mismatch →
     `degraded` (or `offline` when unreachable);
   - the observed `service_max_duration` is recorded and used.
2. `describe()`:
   - advertise `duration.maximum = min(30, configured service_max_duration,
     observed service_max_duration)` (configured value when health has not run);
   - `availability` is `ready` only when enabled **and** explicitly configured
     ready **and** the model document carries `peak_vram_mib`; otherwise
     `unqualified`/`disabled`. Expose a `last_health` snapshot (health status,
     cached, revision, max duration) that Core can use at startup to downgrade
     an unhealthy model; do not perform I/O in `describe`.
   - expose the ownership binding for Runtime validation:
     `backend_id`, configured `unit`, `device_uuid`, `base_url` (properties or
     a `runtime_binding()` method) so the lead can wire CS-04.
3. Keep the public error codes: map upstream 409/429/400/timeout/lost POST to
   `UPSTREAM_ERROR`, `UPSTREAM_UNKNOWN`, `MODEL_UNAVAILABLE` or `TIMEOUT` —
   never a lowercase or non-contract code. `interrupted` stays
   `UPSTREAM_ERROR` with a sanitised message.
4. Validate the downloaded WAV/OGG from bytes before writing:
   - WAV: RIFF/WAVE, PCM16, data chunk size matches the actual bytes;
   - OGG: real Ogg pages (capture pattern, page segments, BOS/EOS), not a
     27-byte stub. Add a small valid, decodable OGG fixture (embedded base64 if
     no encoder is available; do not download).
   - Reject mismatched `format`/`media_type`/size and missing artifacts.
5. The metadata `path`/`download_url` must never be used; fixed paths only;
   exactly one `POST /audio/generate` even when the response is lost.

## CS-04 coordination (do not edit Core)

- Document the dedicated unit/endpoint contract in
  `ops/stable-audio/README.md` and the configuration example: each enabled
  backend has exactly one dedicated unit, device UUID and loopback endpoint;
  the existing Stable Audio service stays untouched.
- Report the exact config keys and properties Runtime/Core must consume.

## CS-21 documentation (adapter side)

- `ops/stable-audio/README.md`: state that upstream `interrupted` maps to
  `UPSTREAM_ERROR` because the public enum has no `interrupted`; note the
  dedicated-instance prerequisites, cache/revision checks and the fact that
  real qualification is an operator gate.
- Do not edit `docs/` or `contracts/`.

## Regression tests

- Empty `/models`, uncached model, revision mismatch, `cuda_available: false`,
  low `service_max_duration` (3), unreachable/timeout, 409/429/400, lost POST,
  malformed/truncated WAV, invalid OGG, metadata mismatch, valid WAV and valid
  OGG, and a `describe()`/`health()` test that the advertised maximum matches
  the observed limit.
- Keep all existing tests green and model-free/offline (`httpx.MockTransport`).

## Verification

`uv run pytest tests/backends -q` and `uv run pytest tests/core -q` must pass.
Commit on `fix/w4-backends`. Report base/HEAD, files, commands, pass/fail, the
config keys Runtime/Core must add, and any unverified real-service condition.
