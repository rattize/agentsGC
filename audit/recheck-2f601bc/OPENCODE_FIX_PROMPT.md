# OpenCode remediation brief for 2f601bc

Work from current main after the independent audit of `2f601bc`. Read
`AGENTS.md`, the original architecture and `docs/ACCEPTANCE_TESTS.md`,
`docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`, and the reports under
`audit/recheck-2f601bc/`. Preserve the baseline contracts and previously fixed
R01–R10 regressions. Use the configured DeepSeek model, up to three owners
in separate worktrees and Core-led wiring. Follow the maintainer contract
procedure for any signature or public semantics change.

1. **P0, S02–S04** — Validate the merged adapter/runtime binding and global
   device identity before any HTTP health, reclaim, start or stop. A rejected
   backend makes zero requests and unit operations, while CPU app service
   remains available. Verify the same GPU for the lock, observation and
   worker. Preserve prior PID identities without treating stale identity
   evidence as a complete snapshot after a failed pre-stop query. Add the
   worker-PID turnover case and require quarantine when residual compute cannot
   be attributed.
2. **P0/P1, S01/S06/S07** — A started unit's HTTP process may still be
   initializing. Bound readiness by the claim deadline and cancellation.
   Prove delayed success, persistent failure, cancellation and startup/idle
   restart with the real Core and HTTP adapter combined against the fixture.
   Never retry the generation POST after an uncertain acknowledgement. On a
   successful load, propagate the updated duration maximum and default to
   public REST/MCP without a diagnostic GET. Before any worker side effect,
   return the correct wait reason for a transient incomplete GPU sample.
3. **P1, S05/S08/S09** — Account for bytes across reservation,
   materialisation, rename and worker staging. Convert the audit's
   synchronized rename/scan sequence into a regression and test it alongside
   normal mixed API uploads. Keep SQLite writer contention inside deadline
   semantics including SQLITE_BUSY after the database busy timeout. Discard
   unregistered artifacts and preserve cancel ordering. Validate mandatory
   PNG palettes and translate invalid deflate to contracted errors while
   retaining valid indexed and Adam7 support.
4. **Integration gate** — The diagnostic `verify.py` documents actual
   observations and finishes successfully when it reproduces a defect. Add
   assertions for the corrected outcomes. Re-run the contract validator,
   standard pytest, both browser engines at both viewports, real MCP stdio,
   MCP suite, Web typecheck/build/tests and wheel installation workflow.
   Preserve all existing test cases and document skips, failures and exact
   commands.

Use only temporary stores, in-process or loopback services and fixture units
for standard work. Keep the existing Stable Audio service untouched. Model
weights, physical GPU qualification, externally hosted inference and public
exposure are out of scope. A16 remains a separately approved operator gate
after P0/P1 with an isolated unit and existing cache.
