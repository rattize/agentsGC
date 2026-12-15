# Recheck 2bac20c — Backends (U03, U04)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,BACKEND_SPEC,GPU_LIFECYCLE,ASSET_SPEC}.md`,
`prompts/agent-backends.md`,
`audit/recheck-2bac20c/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-2bac20c/reproduce.py`.

Owned paths: `studio/backends/stable_audio/`, `ops/stable-audio/`,
`tests/backends/`. Do not edit `studio/core/`, `studio/runtime/`,
`studio/storage/`, `studio/backends/paths.py`, `studio/api/`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.  A separate
Worker-budget package owns `studio/backends/paths.py`; Core owns the
dispatcher wiring.

## U03 (Medium) — the readiness window bounds the whole HTTP exchange

The audit's loopback server returns headers immediately and streams the body
every ~35 ms.  With a 120 ms window, readiness failed after 287 ms and one
`/health`; with a 35 ms window, a second `/health` was sent at ~35.6 ms.

- Wrap each GET **including reading the full response body** in one monotonic
  deadline (`asyncio.timeout`/`wait_for` with the remaining window).  A slow
  body must end at the window, not at the configured per-read timeout.
- Check the deadline immediately before every retry GET and before the load
  decision; after expiry issue zero further requests.  A connect refusal that
  occurs before expiry may retry, but the sleep/backoff must not cross the
  deadline and then send a request.
- Keep `/health` 401/403 immediate, non-200 skipping `/models`, cancellation,
  zero-window, one load, one generate POST and no retry after an uncertain
  acknowledgement.

Regressions: real loopback slow-body `/health` and `/models` (chunked body,
window 120 ms) → elapsed bounded near the window, only the expected GETs, 0
load/generate, `MODEL_UNAVAILABLE`; 35 ms window with persistent connection
refusal → exactly one `/health` (no GET after the deadline); success just
inside the window still loads/generates once; auth/cancel/zero-window tests
kept.

## U04 (Medium) — a failed probe cannot overwrite a qualified bound

The audit: authenticated health/catalogue succeeds with 3 s; the next
`GET /v1/backends` gets health 20 s and catalogue 503; REST max/default becomes
20/10, adapter stays `qualified=True`, and 4 s goes from 422 to 503.

- Treat the observed `service_max_duration` as **probe-local**.  Do not mutate
  `_observed_max_duration` while parsing `/health`.
- Publish the value and the qualification flag together only when the probe is
  fully `ok` (health 200, catalogue 200, CUDA/cache/revision checks) or when
  the corresponding load succeeds.  A failed/degraded probe must leave the
  previous qualified value and flag untouched; a failed load still clears and
  keeps it unqualified.
- `describe()` advertises only the qualified bound; `last_health` may expose
  the raw probe value plus `qualified`.  No HTTP/unit action in `describe`.
- Keep the successful first-load, failed-generate, failed-load, and
  `/v1/backends` recovery behaviour.

Regressions: qualify 3 s → health 20 s + catalogue 503 → REST/describe still
3/3 and 4 s remains 422, adapter qualified; then a fully ok re-probe with 20 s
publishes 20; failed load keeps 30; diagnostic-first and concurrent load cases;
real stdio MCP parity is QA's integration step.

## Verification

`uv run pytest tests/backends -q` and `uv run pytest -q` must pass.  Commit on
`fix/r4-backend`.  Report base/HEAD, files, commands + pass/fail, per-finding
evidence with before/after, and the exact `qualified`/`last_health` semantics
QA must use.  Do not claim a finding closed without a regression that fails on
the base.
