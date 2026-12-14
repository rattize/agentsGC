# Recheck F3 — queue, publication, legacy snapshots (R05, R07, R09, R10 provenance)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{JOB_LIFECYCLE,DATABASE_SPEC,ASSET_SPEC,API_SPEC,SECURITY}.md`,
`audit/recheck-58e1d50/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-58e1d50/verify.py`, and `docs/REMEDIATION_PROGRESS.md`.

Owned paths: `studio/core/{jobs,dispatch,assets,db}.py`, `tests/core/`
(queue/deadline/publication/snapshot/provenance tests only).
Do not edit `studio/app.py`, `studio/core/{container,registry,media}.py`,
`studio/api/`, `studio/storage/`, `studio/runtime/`, `studio/backends/`,
`web/`, `mcp/`, `contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## R05 — deadline must survive SQLite writer contention

A 1s job whose `publish_success` waits 1.25s for `BEGIN IMMEDIATE` currently
returns SUCCEEDED and publishes one asset.  Fix:

- Pass the claim's monotonic deadline into the publication path.
- Check it immediately after the transaction acquires the writer lock and
  again after all rows are prepared, immediately before COMMIT.  If expired,
  roll back and raise a distinct `CommitExpired` (or equivalent) that the
  dispatcher routes to the existing TIMEOUT terminal path, discards the
  collected files, releases the slot only after verified cleanup, and leaves
  zero asset rows and zero published files.
- Preserve cancel-before-deadline ordering: a persisted cancel intent still
  wins; only `CLEANUP_UNVERIFIED` may override it.
- Do not hold the DB transaction while doing filesystem copies or runtime
  calls.  Keep the transaction short.
- Regression: real SQLite, a second connection holds `BEGIN IMMEDIATE` for
  1.25s after publication starts; assert `FAILED/TIMEOUT`, `artifact_ids=[]`,
  no assets rows, no object files, slot released; also a non-expired job still
  succeeds.  Keep the existing commit/CAS/crash tests.

## R07 — reject preview-only results before publication

A valid PNG returned as `role="preview"` currently yields SUCCEEDED with
`artifact_ids=[]`, which violates the Job contract.  Before any DB commit:

- Validate the whole result: allowed roles, preview kind, parent references
  and at least one non-preview (`source` or `derived`) artifact.
- A preview-only result terminates `FAILED/ARTIFACT_INVALID` with zero asset
  rows and zero published bytes.
- A mixed source+preview result still publishes and its Job document
  validates against the shared `Job` schema.
- Do not weaken the existing unknown-parent/cross-project provenance handling.

Regression through REST for preview-only, mixed source/preview, and a
contract validation of the returned Job.

## R09 — legacy queued rows must compare the stored model digest

`_snapshot_error` currently returns compatible for a NULL fingerprint before
comparing the stored `model_digest`.  A legacy queued job whose model definition
changed then runs.  Fix:

- Always compare the stored `model_digest` with the current model definition
  before accepting a NULL-fingerprint legacy row.  A mismatch is
  `MODEL_UNAVAILABLE` and the adapter must execute 0 times.
- Only a matching digest may be backfilled with the current execution
  snapshot; the plan still uses the stored `model_json`.
- Record the migration policy for legacy rows whose old backend settings are
  unknowable (adopt current settings only after the model digest matches;
  otherwise fail closed).  Report the wording to the lead; do not edit docs.
- Regression: migrate an old DB row with NULL fingerprint twice, once with
  the same model definition (runs) and once with a changed definition
  (FAILED/MODEL_UNAVAILABLE, zero adapter executions).  Keep the existing
  legacy positive test.

## R10 — safe provenance audit reason

`_publish_assets` writes the raw adapter-provided `parent_path` into the audit
detail for an unknown parent.  Replace it with a safe reason that does not
retain adapter/host path strings (for example `unknown_parent_path` plus an
ordinal or artifact role).  Update the existing provenance test to assert the
path is absent and the safe reason is present.  This is a cleanup commit
separate from R05/R07/R09 behavior fixes.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass.  Commit on
`fix/r3-queue` in logical commits (R05, R07, R09, R10 cleanup).  Report
base/HEAD, files, commands, pass/fail, finding evidence, the migration policy
wording, and any interface F1/F4 must honor.
