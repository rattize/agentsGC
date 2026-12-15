# Recheck 210ad7f — Backends (V06)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,BACKEND_SPEC,GPU_LIFECYCLE,ASSET_SPEC}.md`,
`prompts/agent-backends.md`,
`audit/recheck-210ad7f/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`
and `audit/recheck-210ad7f/reproduce.py`.

Owned paths: `studio/backends/stable_audio/`, `ops/stable-audio/`,
`tests/backends/`. Do not edit `studio/core/`, `studio/storage/`,
`studio/runtime/`, `studio/backends/paths.py`, `studio/api/`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## V06 (Low) — a successful load must qualify only its own probe snapshot

The audit holds the successful `POST /models/load`, lets a diagnostic probe
observe 20 s with a 503 catalogue, then releases the load.  The published bound
stays 3 s, but `last_health` is the diagnostic's 20 s snapshot with
`qualified=True`: the load writes its qualification flag into whatever
`self._last_health` currently is.

- After a successful load, qualify the snapshot captured by that load attempt
  (the one whose `max_duration` was published), not a newer `_last_health`
  written by a concurrent diagnostic.  If `_last_health` is still the load's
  snapshot, update it in place; if a diagnostic replaced it, leave the
  diagnostic snapshot unqualified (or restore the load snapshot, but never mark
  the diagnostic's value as qualified).
- Keep the published bound/value and `adapter.qualified` at 3 s; `describe()`
  must not change.  A failed load still clears/keeps unqualified; a failed
  generation does not revoke.
- Regression: real `StableAudioAdapter` + MockTransport; hold `/models/load`,
  run a degraded health probe with a different max (20 s), release the load;
  assert `describe()`/REST bound 3, `adapter.qualified` true,
  `last_health["qualified"] is False` for the 20 s diagnostic and
  `last_health["max_duration"] == 20`.  Also cover the no-concurrent-probe case
  where the load snapshot itself becomes qualified, and failed load/failed
  generate.

## Verification

`uv run pytest tests/backends -q` and `uv run pytest -q` must pass.  Commit on
`fix/r5-backend`.  Report base/HEAD, files, commands + pass/fail, before/after
evidence, and the exact `last_health`/`qualified` semantics QA must use.  Do
not claim V06 closed without a regression that fails on the base.
