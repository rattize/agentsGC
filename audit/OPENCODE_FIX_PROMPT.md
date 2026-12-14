# OpenCode implementation brief — remediate the Creation Studio audit

Run in the Creation Studio repository root. The baseline specification commit is
`4656e7c`. The audit reviewed application commit `a6073a2`. Start from the current
integration HEAD that includes this audit. Preserve the audit as a historical
record. Read `AGENTS.md`, `docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN,GPU_LIFECYCLE}.md`,
`prompts/codex-audit.md` and the owning role prompts. Read
`audit/{AUDIT_REPORT,REQUIREMENTS_MATRIX,FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`.
Treat the committed OpenAPI, schemas and interface files as authoritative.
Include the idle acceptance clarification in `08ef632`.

The objective is to close CS-01 through CS-21 and produce a reliable model-free
release candidate with a safe basis for dedicated Stable Audio qualification.
Fix the demonstrated failures and add regressions that fail before the fixes.
Keep each change within its owner's scope. Core owns application wiring,
the root lock and configuration, migrations and package metadata. Follow the
maintainer-led contract change procedure for real ambiguities. Preserve the
existing public error enum and compatibility while a decision is pending.

## Execution order and ownership

Run at most three owners at once in separate worktrees. Use the configured
DeepSeek provider/model for OpenCode agents. Require each owner to report
base SHA, resulting commit, files, commands, pass/fail and open findings.
Merge with the Core integration owner. Avoid shared-file writes and preserve
user changes. Commit work by package or by a logically independent correction.

1. **Core W1** — data-root lifetime exclusion before initialization, safe
   startup/shutdown and restart, immutable queued model/config snapshots,
   persisted LOADING, claim-based deadlines through publication, ordered
   cancellation and cleanup before slot release. Coordinate the Runtime
   contract before changing its callers.
2. **Runtime W2** — fail closed when compute, cgroup or ownership is unknown.
   Track partially started units and account for a delayed start during stop,
   timeout or shutdown. Use the unit assigned to the backend/profile, serialize
   idle, reclaim, admission and re-observation, and preserve independent CPU
   service. Add an isolated fixture worker that can actually exit unexpectedly.
3. **Backends W4** — in parallel, extend the local Stable Audio HTTP fixture
   to verify cache/CUDA/revision/duration and valid WAV/OGG. Coordinate the
   verified unit and loopback endpoint binding with Runtime, and error/schema
   propagation and wheel packaging with Core. A lost generate response must
   still produce at most one upstream POST.
4. **Core W3** — after Core defines the commit boundary, implement bounded
   streaming body intake, stable directory and file handles, private copies,
   bounded format validation, reliable content/inspection, assets and parent
   provenance, and tombstone/orphan storage reclamation.
5. **Frontend/MCP W5** — align documented loopback launch, same-origin HTTP
   policy and dev proxy, coordinate managed Host/Origin and secrets with Core.
   Make the MCP model-reference alternatives explicit and include waveform
   PNGs by MIME. Correct preview-cap test fixtures and assert successful
   bounded outcomes. Preserve structured error and REST parity.
6. **Integration W6** — reproduce the failures below and all acceptance
   gates on integrated HEAD. Bind tests to job and asset IDs, require explicit
   Chromium and Firefox results on both viewport sizes, and use real stdio
   and real server processes in the model-free release checks.

The work-package table in `audit/REMEDIATION_PLAN.md` gives owned paths,
dependencies, finding IDs, required corrections and regression criteria.
If two packages need the same file, have its declared owner make the shared
change. Record decisions on the upstream interrupted code and idempotency
semantics through the maintainer workflow.

## Acceptance that must be demonstrated

- A second Studio opening the same root cannot read/write as an owner or
  interrupt live jobs. A separate data root can still provide CPU work when
  GPU ownership is unavailable. A real restart after a test-owned SIGKILL
  interrupts active jobs, preserves completed jobs and resumes only compatible
  queued jobs. A cold worker persists LOADING before RUNNING.
- A GPU job cannot start until any previous or partially started worker has
  been confirmed reclaimed. Incomplete sensor/unit evidence quarantines new
  GPU work. Separate fake units and loopback fixtures prove routing across
  backend profiles, shutdown, OOM, timeout, cancellation and idle races.
  Signal operations stay within operator-authorized Studio test units.
- No job publishes bytes after cancellation or expiry wins. Invalid output,
  mismatched media, malicious or malformed metadata, invalid uploads and
  corrupted objects are handled consistently and without partial
  publication. Streaming requests stop reading when the configured body cap
  is exceeded. Deletion preserves provenance and releases file capacity.
- The documented single-user local web setup works with exact Origin and Host
  controls. A real agent over MCP and an operator over the GUI can read the
  same ID and bytes. The browser checks prove image decode, audio playback,
  GLB orbit, voxel rendering, progress, cancellation and errors.
- Build and install the wheel from an empty working directory, migrate a
  clean DB and complete a job. Verify protocol initialization, all 12 tools,
  model schemas, errors, and preview byte enforcement through the real stdio
  entry point. Keep existing test cases and strengthen assertions.

Run the offline dependency-resolved equivalent of the following as part of
the merge gate. Setup, if necessary, is a separate dependency-only step.

```bash
uv run --locked --no-sync python contracts/validate.py
uv run --locked --no-sync pytest -q
(cd mcp && uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
```

Re-run the isolated commands in `audit/TEST_RESULTS.md` and turn each result
that demonstrated a defect into a regression that asserts the corrected
behavior. Diagnose lint failures and report configured versus ad hoc checks.
Record failures, skips and unverified conditions. Do not weaken contracts,
acceptance criteria, test assertions, checks or isolation to produce green
counts. Do not add unrelated backends, refactors or infrastructure.

Keep all standard runs model-free with loopback and temporary stores.
Do not download weights, install inference environments, operate the existing
Stable Audio service, terminate unrelated processes, expose a server publicly,
or send external notifications. Never log credentials, prompts, host file
paths or raw upstream exceptions. A16 is a separate operator-authorized gate
only after P0/P1 pass. Use a dedicated unit and existing cache, and record
the full A16 measurements for start, reuse, cancellation, failure/idle
unload, profile switch, cgroup, external activity and VRAM. Until then label
physical GPU and real Stable Audio qualification as unverified.
