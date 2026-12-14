# Remediation W1 — Core ownership, deadlines, snapshots, packaging

You are the Core remediation agent. Work only in the assigned worktree. Read
`audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-01, CS-05, CS-09,
CS-10, CS-18, CS-20 Core side), `audit/REMEDIATION_PLAN.md` (W1),
`audit/TEST_RESULTS.md`, and `docs/{GPU_LIFECYCLE,JOB_LIFECYCLE,DATABASE_SPEC,API_SPEC,SECURITY}.md`.

Owned paths: `studio/app.py`, `studio/core/{container,dispatch,jobs,registry,db,schema,sessions,config}.py`,
`studio/api/{deps,session}.py` only where CS-14/Core requires, new
`studio/core/storelock.py` and `studio/core/resources.py`, `migrations/`,
`pyproject.toml`/`uv.lock`, `config/`, `tests/core/`, root `README.md` only for
the curl examples.

Forbidden: `studio/runtime/`, `studio/backends/`, `studio/storage/`,
`studio/api/{assets,bodies,errors}.py`, `studio/core/{assets,media}.py`, `web/`,
`mcp/`, `tests/runtime/`, `tests/backends/`, `tests/integration/`, `tests/e2e/`,
`contracts/`, `audit/`, `docs/` (except recording nothing here; the lead edits docs).

## CS-01 — data-root lifetime exclusion (P0)

- Add `studio/core/storelock.py`: exclusive non-blocking `fcntl.flock` on
  `<data_dir>/studio.lock`, acquired **before** migrations/DB/objects/recovery,
  held for the process lifetime, released on clean shutdown and on failed
  startup. Use an explicit `StoreLocked` exception.
- `Container.start()` acquires it first; `Container.close()/aclose()` releases.
- The ASGI lifespan must refuse to serve and exit non-zero when the lock is
  held: no migrations, no recovery, no slot release, no API. Log only a
  sanitised code. A second Core on the **same** data root must never touch the
  store; a different data root must still serve CPU/mock work when the GPU lock
  is unavailable.
- Ensure recovery runs only after the store lock is held.
- Regression (subprocess level): process A runs a job and holds the store;
  process B with the same data root exits non-zero and A's job/slots/inputs/
  objects/staging are unchanged; after A is SIGKILLed, a new process acquires
  the lock and recovers correctly; a different data root still serves CPU work.

## CS-05 — one claim-based deadline through publication (P0/P1)

- Compute one monotonic deadline at claim (`claimed_monotonic +
  timeout_seconds`) and use it for prepare, admission, execute, validation,
  collection and the success CAS. Set `Plan.timeout_seconds` to the remaining
  whole seconds (minimum 1) at execution start.
- Check the deadline before each stage; on expiry: persist cancel intent,
  `runtime.cancel`, `runtime.finish(keep_warm=False)`, then terminal
  `FAILED/TIMEOUT` with zero published artifacts.
- Persist the cancel intent before terminal failure: a user cancel that wins
  must end `CANCELLED` even if the deadline also elapsed; a timeout must not
  overwrite a persisted `CANCELLING`. `CLEANUP_UNVERIFIED` is the only failure
  that may override `CANCELLING`.
- Release the slot only after verified cleanup. On `CLEANUP_UNVERIFIED` keep the
  slot assigned, enter quarantine and do not start new GPU work.
- Do blocking collection/validation/DB work with `asyncio.to_thread` so other
  lanes and cancellation are not stalled.
- Pass through every public `ErrorCode` raised by adapters/runtime (at least
  `MODEL_UNAVAILABLE`, `INVALID_INPUT`, `CONFLICT`, `TIMEOUT`, `GPU_OOM`,
  `WORKER_CRASH`, `UPSTREAM_ERROR`, `UPSTREAM_UNKNOWN`, `ARTIFACT_INVALID`,
  `CLEANUP_UNVERIFIED`, `DISK_FULL`, `CANCELLED`); unknown codes → `INTERNAL`.
- Regression with barriers: deadline at prepare, after execute, after
  placement, before CAS; cancel-before-deadline and deadline-before-cancel;
  assert zero artifacts, one terminal state, slot release semantics.

## CS-09 — immutable queued snapshot (P1)

- At submit, persist a fingerprint of everything that affects execution:
  the model document digest plus the backend's effective settings digest and
  the runtime profile identity. Keep the existing `model_json`.
- At claim, recompute from the current registry/settings. If the model is
  missing/not ready, the backend is disabled/removed, or the fingerprint
  differs, terminate `FAILED/MODEL_UNAVAILABLE` before any inference call and
  do not start the adapter.
- `build_plan` must use the stored model snapshot for resources, schema and
  timeout; use current backend settings only for routing after the fingerprint
  check.
- An unrelated configuration change must not block the job. Re-sending an
  accepted key must still return the original job.
- Regression: changed timeout for the same id/version, disabled/removed model,
  backend setting change, unrelated change, existing DB migration, and assert
  inference call counts (0 when rejected).

## CS-10 — persist LOADING (P1)

- `record_progress` must persist `PREPARING → LOADING` on the first LOADING
  emit and `LOADING/PREPARING → RUNNING` on the first RUNNING emit, fenced and
  revision-bumped; warm jobs skip LOADING.
- Ignore progress after `CANCELLING`/terminal or from a stale fence. Throttle
  normal progress to at most 1 Hz per (job, fence, stage) and clear marks on
  terminal.
- Regression through REST: hold a cold load, assert state `LOADING` and
  revision; warm job never reports LOADING; cancel during LOADING; restart.

## CS-18 — wheel packaging (P2)

- Ship the runtime assets in the wheel: `migrations/*.sql`,
  `contracts/interfaces/*.json|pyi`, `contracts/schemas/*.json`,
  `contracts/openapi.yaml`. Use a single source: hatch `force-include` from the
  repository root into `studio/_assets/...` at build time; do not hand-copy
  files into `studio/`.
- Add `studio/core/resources.py` resolving asset roots both in editable
  checkouts (repo root) and installed wheels (`studio/_assets`), and update
  `studio/core/{schema,db,jobs}.py` to use it.
- Regression: build a wheel, unpack it into a temp dir, run from an **empty**
  working directory with `PYTHONPATH=<unpacked>` using the existing venv:
  `import studio.app`, `create_app` with a fresh temp data dir, migrate, submit
  and complete one mock job, and `python -m studio.core.config digest` from
  stdin. No network.

## CS-20 — Core file modes and sanitised logs (P1)

- Create the data root `0700`, DB `0600`, backups `0600`, secret atomically
  with `os.open(..., O_CREAT|O_EXCL, 0o600)`; do not rely on umask.
- Replace `logger.exception`/traceback logging in dispatch/app with sanitised
  records: request/job id, public code, elapsed, size — never prompts,
  credentials or host paths.
- Change the digest helper to read the token from stdin (`digest` with no
  argument) and document it; keep no plaintext in argv examples.
- Regression: permissive umask still yields 0700/0600; a forced exception logs
  no prompt/path/token; MCP/Core logs stay clean.

## Verification

`uv run pytest tests/core -q` must pass with the wave 0/1/2 tests intact, plus
the new regressions. `uv run pytest -q` may fail in other suites only if the
change intentionally requires the lead's integration; report it. Commit on
`fix/w1-core` as logically independent commits. Report base/HEAD, files,
commands, pass/fail, and any cross-package interface you need from W2/W3/W4
(runtime unit binding, storage commit boundary).
