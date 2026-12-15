# Recheck 0d9a9ea — W3 Stable Audio readiness and capability (T03, T04 adapter)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{BACKEND_SPEC,GPU_LIFECYCLE,API_SPEC}.md`,
`audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-0d9a9ea/verify.py`, `docs/DECISIONS.md` D31/D37 and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/backends/stable_audio/`, `ops/stable-audio/`,
`tests/backends/`. Do **not** edit `studio/core/`, `studio/runtime/`,
`studio/storage/`, `studio/api/`, `web/`, `mcp/`, `contracts/`, `audit/`,
`docs/`, `config/`, `migrations/`.

## T03 (P1) — the readiness deadline governs each GET and the load decision

The audit: with a 50 ms readiness window and a `/health` response delayed by
150 ms, the adapter still sent `POST /models/load` at ~155 ms and generated.
With `/health` 401 followed by a `/models` disconnect, both were retried five
times and the 401 was lost.

- Apply one monotonic readiness deadline to every GET and to the load
  decision. A per-request timeout = `min(request_timeout_seconds, remaining)`;
  a response that arrives after the window must not be accepted and must not
  reach load/generate. Keep the claim deadline and cancellation.
- Classify retries by exception type: only a connection refusal
  (`httpx.ConnectError`/`ConnectTimeout`) before any response is a retryable
  startup wait. A read timeout, protocol error, or a response followed by a
  failure is **not** retried.
- Preserve explicit answers: on `/health` 401/403 (and any non-200) do not send
  `/models`; keep the health status/code and fail `MODEL_UNAVAILABLE` (or the
  existing mapped code) immediately. A `/models` failure after a 200 `/health`
  is a reachable-but-degraded service, not a refusal.
- Keep exactly one `/models/load` and one generate POST on success; never retry
  generate after an uncertain acknowledgement. `health()` still probes without
  a readiness window.
- Document the zero-window rule (one probe, never load after expiry).

Regressions: slow `/health` and slow `/models` crossing the window → 0
load/generate; success just inside the window → 1/1 and a valid WAV; 401/403
followed by a disconnect → exactly one `/health`, zero `/models`, zero
load/generate; read timeout and cancellation; keep all existing readiness,
401, degraded, uncertain-ack and cold/warm tests.

## T04 adapter (P1) — only a qualified snapshot advertises the observed bound

The audit: load qualifies max 3 s, the first generate fails, REST still
advertises 30 s and accepts 4 s. W1 moves the dispatcher's registry refresh to
a `finally` around execute. The adapter must expose the observed bound only
after a successful load:

- Track a `qualified` flag: false at the start of each `load`, true only after
  a successful load response. `describe()` uses `_observed_max_duration` only
  when qualified; before that it keeps the configured/service bound (30 s).
  `last_health` may include the flag.
- A failed load must not advertise the probed value as qualified. A later
  successful load publishes it; a failed generation after it does not revoke
  it.
- Do not add HTTP, unit or `/v1/backends` reads. Keep the frozen Adapter
  protocol and error codes.

Regressions: load ok + generate 500 → adapter `describe()` max 3, and with
W1's wiring REST max 3 / 4 s submit 422; a failed load keeps max 30; a
successful retry publishes 3; no extra POST/probe.

## Verification

`uv run pytest tests/backends -q` and `uv run pytest -q` must pass. Commit on
`fix/r3-backend`. Report base/HEAD, files, commands + pass/fail, per-finding
evidence, and the exact `qualified`/`last_health` interface W1/W5 must use.
