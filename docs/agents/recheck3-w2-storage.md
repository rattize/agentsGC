# Recheck 0d9a9ea — W2 storage staging budget (T02)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ASSET_SPEC,SECURITY,ARCHITECTURE}.md`,
`audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN,OPENCODE_FIX_PROMPT}.md`,
`audit/recheck-0d9a9ea/verify.py`, `docs/DECISIONS.md` D34/D35 and
`docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/storage/` (including a new `studio/storage/staging.py` if
useful), `studio/backends/paths.py`, `tests/core/test_storage_capacity.py` and
storage/body-limit tests. Do **not** edit `studio/core/`,
`studio/backends/{mock,stable_audio}/`, `studio/runtime/`, `studio/api/`,
`web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## T02 (P0) — reserve the output budget before staging bytes exist

The audit: store cap 100 B, reserve 1 B, a normal `mock-image` job writes 255 B
into `staging/<fence>` before `collect`; `usage()==255`, `reserved_bytes==0`,
then `FAILED/DISK_FULL` with no public assets. Staging must be bounded **before**
the adapter writes.

Agreed interface with W1 (do not change it without reporting):

- New `studio/storage/staging.py`: a process-local registry from a resolved
  staging directory to a write gate, e.g.
  `register_staging_limit(path, gate)` / `unregister_staging_limit(path)` /
  `staging_write(path, size)` context manager. If no gate is registered (fake
  plans in tests), it is a no-op.
- `ObjectStore.new_staging(fence)` registers a gate; `cleanup_staging` and
  `cleanup_all_staging` unregister it. The gate checks, while holding the store
  ledger lock, `usage() + reserved_bytes + size <= store_bytes - reserve_bytes`
  (and the free-space reserve), then yields so the write happens inside the
  gate. On overflow raise `StorageError("DISK_FULL", ...)`.
- `studio/backends/paths.write_artifact` wraps its file write in
  `staging_write(root, len(data))` and converts a storage failure to
  `RuntimeFault(exc.code, exc.public_message)` so the runtime maps it to the
  public error. Keep the symlink/escape checks and return path unchanged.
- `ObjectStore` requires W1's `ownership` (settable attribute, may be absent in
  unit tests): check it before staging writes, placement, rename and input
  copies. This is additive; do not import `studio.core.container`.
- `collect` must still reserve the placement copy before copying, and must
  reject a staging tree whose output is over `max_job_bytes` with
  `DISK_FULL`/`ARTIFACT_INVALID` as appropriate. Do not double count staging
  bytes: `usage()` keeps counting settled staging files, `reserved_bytes`
  covers not-yet-written placement/input/upload bytes.
- Failure, cancel, restart and `cleanup_staging` must leave no temp and return
  the reservation. Existing S05/R06 invariants
  (`usage() + reserved_bytes <= store_bytes - reserve_bytes` in every
  interleaving) stay.

Regressions (must fail on the base):

1. The audit case with the real mock backend and `store_bytes=101,
   reserve_bytes=1`: job ends `FAILED/DISK_FULL`, zero public assets, staging
   removed, and a sampler that polls `usage()+reserved_bytes` during execution
   never exceeds 100. (If the mock's first artifact is larger than the budget,
   it fails before writing.)
2. A budget exactly fitting a small generated artifact succeeds and settles to
   `usage()+reserved_bytes == bytes`.
3. A fixture adapter/runtime that uses `write_artifact` to emit more than the
   budget is rejected with `DISK_FULL`, leaves no fragment, and a subsequent
   normal job can run after cleanup.
4. Concurrent upload + generation and private inputs still stay within budget
   (extend the existing mixed tests; keep KI-5 non-flaky).
5. Failure/cancel/restart reclaims the staging budget and removes temps.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass. Commit on
`fix/r3-storage`. Report base/HEAD, files, commands + pass/fail, finding
evidence, the exact registry/write-gate interface, and any limitation for
workers that bypass `write_artifact`.
