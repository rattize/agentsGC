# Recheck 2f601bc — G3 storage, deadline, PNG (S05, S08, S09)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ASSET_SPEC,SECURITY,API_SPEC,JOB_LIFECYCLE}.md`,
`audit/recheck-2f601bc/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-2f601bc/verify.py`, `docs/DECISIONS.md` D27, and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/storage/`, `studio/core/{media,db,assets}.py`,
`studio/api/assets.py`, `tests/core/` storage/media/publication/capacity tests.
Do not edit `studio/core/{jobs,dispatch,container,registry}.py`,
`studio/app.py`, `studio/api/{catalog,errors,session}.py`, `studio/runtime/`,
`studio/backends/`, `web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`,
`migrations/`.

## S05 — capacity must be stable across temp→object rename

The current ledger materialises a written temp byte before `_finalise_temp`
renames it.  A concurrent `usage()` scan can miss both the old temp and the new
object, so two writers exceed the cap (audit: 158 B with cap 157 B).

- Make accounting exact across the whole lifecycle: reserve, write to temp,
  rename, and finalize must count each byte exactly once.  A robust design is
  to count only finalized files in `usage()`, keep written-but-not-finalized
  bytes in the reservation ledger, and release/materialise the reservation only
  after the rename succeeds (or release it when the temp is unlinked on
  failure).  Apply to `put_bytes`, `put_file`, `collect`, upload intake and
  private input copies.
- Count worker staging bytes and intake bytes explicitly; a job cannot write
  arbitrary staging bytes before collect without consuming budget.  At minimum,
  `usage()` plus `reserved_bytes` must never exceed `store_bytes -
  reserve_bytes` in any interleaving.
- `discard`/error/restart must return the reservation and leave no temp.
- Regression: reproduce the audit's synchronized rename/scan barrier (two
  small PNGs, cap 2*SIZE-1, second passes precheck, first renames during the
  scan) → exactly one saved or usage <= cap, never 2 saved over cap; normal
  mixed API upload/generation; failure and restart reclaim.  Keep KI-5's
  corrected mixed test non-flaky.

## S08 — SQLITE_BUSY after busy timeout must still be a deadline error

A 1s job whose writer lock is held 5.4s returns `FAILED/INTERNAL` because
`BEGIN IMMEDIATE` gives up after SQLite's busy timeout before the guard runs.

- Set the publication transaction's busy timeout to the remaining claim time
  (bounded by the existing DB maximum), and map an expired
  `sqlite3.OperationalError` (`locked`/`busy`) to the existing `CommitExpired`
  path.  A non-expired busy error may still be `INTERNAL`; an expired one must
  be `FAILED/TIMEOUT` with zero assets/files.
- Keep the guard after `BEGIN IMMEDIATE` and before COMMIT, cancel ordering,
  rollback and slot release.
- Regression: 1s job + 5.4s writer contention → FAILED/TIMEOUT, zero assets;
  short 1.25s contention still TIMEOUT; lock released within the deadline →
  SUCCEEDED; cancel-before-deadline still wins.

## S09 — PNG palette and invalid deflate

- For colour type 3, require a valid `PLTE` before the first IDAT (length
  multiple of 3, 1–256 entries) and reject indexed images without it.
- Catch `zlib.error` (including `decompress`/`flush`) and convert it to
  `InvalidMedia`, so an import is 422 and a generated artifact is
  `FAILED/ARTIFACT_INVALID`, never 500.
- Keep the bounded scanline/Adam7 validation, valid indexed and Adam7 fixtures,
  and all prior header/CRC/scanline tests.
- Regression: 1x1 indexed PNG without PLTE → import 422; valid indexed PNG
  accepted; corrupt deflate with correct CRC → import 422 and generated
  artifact ARTIFACT_INVALID.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass.  Commit on
`fix/g3-store-media`.  Report base/HEAD, files, commands, pass/fail, finding
evidence, and any interface G2 must use.
