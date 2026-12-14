# Audit remediation progress

Source: `audit/{AUDIT_REPORT,FINDINGS,REQUIREMENTS_MATRIX,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`.
Audited implementation: `a6073a2`. Baseline specification: `4656e7c` (+ idle clarification `08ef632`).
Starting HEAD for remediation: `ad61598` (includes the audit as a historical record).

This file tracks work packages W1–W6, their branches, commits, findings, and the
regression that proves each correction. The audit documents themselves are not
edited.

## Status board

| Package | Findings | Branch | State |
|---|---|---|---|
| W1 Core ownership / queue / deadlines / packaging | CS-01, CS-05, CS-09, CS-10, CS-18, CS-20 (Core) | `fix/w1-core` | in progress |
| W2 Runtime ownership / unit binding / fail-closed | CS-02, CS-03, CS-04, CS-11, CS-17 | `fix/w2-runtime` | in progress |
| W4 Backends Stable Audio qualification | CS-13, CS-21 (adapter docs) | `fix/w4-backends` | in progress |
| W3 Assets, body limits, storage, provenance, GC | CS-06, CS-07, CS-08, CS-12, CS-16 | `fix/w3-storage` | pending |
| W5 Bundled UX + stdio MCP | CS-14 (web), CS-15, CS-20 (MCP) | `fix/w5-clients` | pending |
| W6 Integration QA / release gate | CS-19, all cross-cutting | `fix/w6-qa` | pending |
| Maintainer | CS-14 Core, CS-21 contract decisions, merge gate | `main` | in progress |

## Maintainer decisions recorded during remediation

- **Upstream `interrupted`** — the public `ErrorCode` enum is authoritative and
  has no `interrupted`; the adapter keeps mapping the upstream state to
  `UPSTREAM_ERROR` with a sanitised message. `docs/BACKEND_SPEC.md` is updated
  to stop describing a non-contract code. A future contract revision may add
  it through the change procedure.
- **Idempotency equivalence** — the key is the canonical *normalised* request
  (schema defaults applied, agent `interactive` downgraded to `normal`, object
  keys sorted, array order preserved). This is documented in `docs/API_SPEC.md`
  and covered by tests for key order, omitted defaults, and priority rewrite.
- **Physical asset GC** — implemented in W3 rather than deferred; the earlier
  "deferred" note in `docs/PROGRESS.md` was wrong and is corrected.
- **Canonical local port** — API `127.0.0.1:8765`, Vite dev `127.0.0.1:5173`
  proxying `/v1` to 8765; both origins are in the shipped development config.

## Verification gate

```bash
uv run --locked --no-sync python contracts/validate.py
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
```

Plus the isolated commands in `audit/TEST_RESULTS.md`, the wheel-from-empty-dir
check, and explicit Chromium + Firefox browser results.
