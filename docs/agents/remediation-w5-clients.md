# Remediation W5 — Bundled UX and stdio MCP

You are the Frontend/MCP remediation agent. Work only in the assigned worktree.
Read `audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-14 web part,
CS-15, CS-20 MCP part), `audit/REMEDIATION_PLAN.md` (W5),
`audit/TEST_RESULTS.md`, `docs/{UI_SPEC,MCP_SPEC,SECURITY,API_SPEC}.md`.

Owned paths: `web/`, `mcp/`.

Forbidden: `studio/`, `config/`, `migrations/`, `contracts/`, `audit/`,
`docs/`, `tests/`, root `README.md`, root dependency files.

The lead has already unified the local port: API `127.0.0.1:8765`, Vite dev
`127.0.0.1:5173` proxying `/v1` to 8765, and the shipped config allows both
origins plus direct same-origin login on 8765. Verify the frontend matches.

## CS-14 — bundled UX (web)

- Confirm the Vite proxy target is 8765 and the documented commands work.
- Login must work when `web/dist` is served directly by Core on 8765 and when
  the Vite dev server is used, with exact Origin/Host controls. Do not add
  permissive CORS assumptions.
- Show `LOADING` as a distinct job state with indeterminate progress; ensure
  cancel is offered in `PREPARING/LOADING/RUNNING/POST_PROCESSING/CANCELLING`.
- Keep polling resilient (backoff 2–15 s), pause when hidden, and do not
  persist tokens.
- Add/adjust unit tests for the above; keep `npm run typecheck`,
  `npm run build`, `npm test` green.

## CS-15 — MCP correctness (P2)

1. `submit_job` input schema must express the model reference condition:
   either `model: {id, version}` **or** `model_id` + `model_version`, mutually
   exclusive, one of them required. Implement `oneOf`/`anyOf` in the published
   JSON schema and enforce it at runtime with a clear `INVALID_INPUT` error.
2. `inspect_asset(inline_image=true)` must select the first preview whose bytes
   are PNG **by MIME/content**, regardless of `kind` (including
   `kind="waveform"`), and attach it only when ≤ 512 KiB. Do not rely on
   `kind=="image"`.
3. Fix the preview-cap test false positive: `PNG_MAGIC` is undefined in
   `mcp/tests/test_tools.py`, the NameError is converted to `INTERNAL`, and the
   assertion only checks "no attachment". Assert real successful outcomes:
   - exact-cap PNG is attached and its bytes equal the fixture;
   - cap+1 is not attached and the tool still succeeds (or returns the
     documented error);
   - non-PNG previews are not attached;
   - `inline_image=false` never attaches;
   - a fixture-module exception fails the test.
4. Distinguish success with attachment, success without attachment and tool
   error in tests. Keep structured error parity (401/403/404/409/422/429/503).
5. Token file boundary: refuse a token file that is group/world readable or
   not owned by the current user (POSIX); read from the file only, never argv
   or logs. Add tests for a 0644 file and a missing file.
6. Keep stdout protocol-only and the 12-tool manifest unchanged.

## Verification

- `(cd mcp && uv sync --locked && uv run pytest -q)` green.
- `(cd web && npm ci && npm run typecheck && npm run build && npm test)` green.
- Optionally run the MCP stdio E2E in `tests/e2e` after the lead merges; report
  if the tool argument shape changes require an integration test update.
- Commit on `fix/w5-clients` (separate commits for web and MCP).

Report base/HEAD, files, commands, pass/fail, and any contract ambiguity you
believe needs the maintainer's decision.
