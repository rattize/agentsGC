# Integration procedure

This document is the maintainer's merge and verification procedure for the
implementation waves.  It complements `docs/IMPLEMENTATION_PLAN.md`.

## Branch and worktree map

| Role | Branch | Worktree | Wave |
|---|---|---|---|
| Foundation / Core | `main` → `impl/core` | repo root → `../creation-studio-core` | 0, 1 |
| Runtime | `impl/runtime` | `../creation-studio-runtime` | 1 |
| Backends | `impl/backends` | `../creation-studio-backends` | 1 |
| Frontend | `impl/frontend` | `../creation-studio-frontend` | 2 |
| MCP | `impl/mcp` | `../creation-studio-mcp` | 2 |
| Integration QA | `impl/tests` | `../creation-studio-tests` | 2 |

Every branch starts from the wave base SHA recorded in `docs/PROGRESS.md`.
Agents commit only on their own branch and only inside their owned paths.

## Merge order

1. **Core** (`impl/core`) — job engine, assets, dispatcher, REST endpoints.
2. **Runtime** (`impl/runtime`) — replaces the `studio.runtime` stub.
3. **Backends** (`impl/backends`) — replaces the `studio.backends` stub.
4. **Core wiring fix-up** — only if the real factories need a composition-root
   adjustment.  Any change stays inside Core-owned files.
5. **Frontend** (`impl/frontend`) — `web/` only.
6. **MCP** (`impl/mcp`) — `mcp/` only.
7. **Integration QA** (`impl/tests`) — tests, CI, acceptance matrix.

Merges are `git merge --no-ff <branch>` on `main`, one at a time, with the full
test suite run after each merge so a regression is attributed to the branch
that introduced it.

## Verification after each merge

```sh
uv sync --locked --extra test
uv run pytest tests/core -q          # after Core
uv run pytest tests/runtime -q       # after Runtime
uv run pytest tests/backends -q      # after Backends
uv run pytest tests/integration -q   # after Integration QA
(cd web && npm ci && npm run build && npm test)
(cd mcp && uv sync --locked && uv run pytest)
```

A wave does not advance until the required suites are green and the acceptance
criteria for that wave are mapped to executed tests.

## Conflict policy

- Overlapping edits are limited to `studio/app.py`, `studio/core/container.py`
  and root dependency files; only Core owns them.
- `studio/runtime/__init__.py` and `studio/backends/__init__.py` are replaced
  wholesale by their owners; Core never edits them.
- If a role needs a contract change, stop and follow the change procedure in
  `docs/IMPLEMENTATION_PLAN.md`; do not edit `contracts/` in a role branch.

## Definition of done for the model-free phase

- A01–A15 and A17 pass with fixtures/mock backends, offline.
- A16 is documented as an operator-run hardware acceptance and is not claimed.
- `web` builds and its tests pass; `mcp` tests pass.
- `docs/PROGRESS.md` records commits, commands, results and open issues.
- A clean final commit on `main` is suitable for the independent Codex audit.
