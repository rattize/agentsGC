# OpenCode remediation brief for the independent re-audit

Work from the current main after the historical independent re-audit of
`58e1d50`. Read `AGENTS.md`, `docs/TASKS.md`,
`docs/IMPLEMENTATION_PLAN.md`, `docs/ACCEPTANCE_TESTS.md`, and the reports
under `audit/recheck-58e1d50/`. The baseline is `4656e7c` plus the idle
clarification in `08ef632`. Keep the shared contracts authoritative and
the previous audit records intact. Use the configured DeepSeek model and
up to three parallel owners in separate worktrees. Core owns app wiring,
settings, migrations and integration merges. Preserve W1–W6 behavior.

1. Close release blockers R01–R04. A managed Stable Audio endpoint can be
   intentionally offline while its dedicated unit is stopped. Prove that the
   valid cold state can progress from HTTP acceptance to one owned unit start,
   fresh authenticated qualification, generation and WAV publication. Test
   idle then cold start again. Keep capability schema, bounds and defaults
   consistent across REST and MCP. Reject mismatched backend unit, device
   and endpoint before any unit action or upstream request. Apply the latest
   external compute, temperature and memory observations at execution
   admission. Retain proof of worker attribution through stop verification
   and quarantine if required evidence remains unknown.
2. Close R05–R09. Reproduce SQLite writer contention with a genuine short
   timeout and ensure an expired job cannot publish. Reject preview-only
   adapter results and non-decodable PNGs even if their container headers,
   CRCs and compressed stream are present. Account for concurrent staged,
   uploaded and pending bytes before committing storage capacity. Preserve
   rank, actor, audit, CAS, rollback and provenance. Compare an existing
   migrated job's recorded model digest before allowing a queued legacy job
   to run. Add a policy for older rows whose backend config is unknowable.
3. Resolve R10 through the maintainer's contract change procedure. Make
   logging of unknown adapter provenance use a safe reason without retaining
   host path strings. Separate genuine behavior corrections from cleanups.

Use `audit/recheck-58e1d50/verify.py` as a reproduction reference. Turn each
case into a regression that checks the expected outcome, including zero
publication, zero start, zero stop and correct terminal/error states where
required. Preserve tests for the formerly broken cases in the original audit.
Run the contract validator, full standard pytest, opt-in browser (both
engines and both viewports), MCP tests, web typecheck/build/tests and wheel
from an empty directory using model-free isolated fixtures. Record exact
results, skip conditions and any open deviations. Do not weaken acceptance
criteria, manufacture status coverage, or mark tests passed based on a
diagnostic script's exit status.

Do not contact or change the existing Stable Audio service, download model
weights, install a large inference runtime, run externally hosted inference
or expose a server. All normal checks use temporary stores and loopback or
in-process fixtures. A16 remains a separately approved operator activity
using dedicated units and existing cache after model-free P0/P1 pass.
