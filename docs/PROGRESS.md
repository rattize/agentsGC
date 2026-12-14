# Implementation progress log

This file is the persistent hand-off record for the implementation waves.  It is
updated by the lead implementation agent after every verified phase.

Baseline: `08ef632` (Codex specification baseline; `4656e7c` plus the idle-VRAM
clarification).

## Status board

| Wave | Scope | State | Evidence |
|---|---|---|---|
| 0 | Shared foundation (package, contracts, config, DB schema, fake API, dev commands) | **done** | `uv run pytest tests/core` → 44 passed |
| 1 | Core engine, Runtime ownership, Backends mocks | pending | — |
| 2 | Frontend, MCP, Integration tests | pending | — |
| 3 | Stable Audio HTTP fixture integration | pending | — |
| 4 | Codex audit (separate phase) | not started | — |

## Wave 0 — shared foundation

Delivered in one commit on `main`:

- `pyproject.toml`, `uv.lock`, `.gitignore`; Python 3.12 pinned through uv,
  test extra with `pytest`, `pytest-asyncio`, `openapi-spec-validator`.
- `studio/contracts/{runtime,adapter}.py`: exact mirrors of
  `contracts/interfaces/*.pyi` (dataclasses, protocols, `RuntimeFault`).
  Parity is enforced by `tests/core/test_contract_parity.py`.
- `studio/core/config.py`: typed settings, profile selection, token digests,
  constant-time authentication, scope/role validation.
- `studio/core/db.py` + `migrations/0001_init.sql`: WAL, `foreign_keys=ON`,
  `busy_timeout=5s`, `synchronous=FULL`, versioned migrations with
  `PRAGMA user_version` and backup-before-destructive.
- `studio/core/{clock,container,cursor,ratelimit,registry,schema,sessions}.py`.
- `studio/api/{errors,deps,bodies,pagination,session,projects,catalog,gpu}.py`.
- `studio/api/fake.py` + `studio/api/fixtures.py`: test-only contract-shaped
  API with deterministic PNG/WAV/GLB/voxel fixtures, bearer auth, idempotency,
  Range export, inspection previews and import.
- `studio/backends/__init__.py`, `studio/runtime/__init__.py`: wave 0 factory
  stubs at the frozen composition-root signatures.
- `config/studio.yaml`, `config/managed.example.yaml`, `config/tokens.example`.
- `tests/core/` (44 tests): contract parity, model-free import boundary, app
  boot/auth/session/Origin/rate limit, config validation, migrations, fake API
  flows, cursor tampering, Range 206/416.

Standard commands that work after wave 0:

```sh
uv sync --locked --extra test
uv run pytest tests/core
CREATION_DATA_DIR=var CREATION_CONFIG=config/studio.yaml CREATION_PROFILE=mock \
  uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
CREATION_PROFILE=fake-api uv run uvicorn studio.app:app --host 127.0.0.1 --port 8766
```

## Open issues

- `studio/api/fake.py` and `studio/api/fixtures.py` are development fixtures.
  They must keep satisfying `contracts/schemas/types.json` after Core adds the
  real job/asset endpoints.
- Real Stable Audio, GPU acceptance (A16) and the independent Codex audit are
  deliberately out of scope for this implementation phase.

## Integration order

Core → Runtime → Backends → Core wiring → Frontend/MCP → Tests, as defined in
`docs/IMPLEMENTATION_PLAN.md`.
