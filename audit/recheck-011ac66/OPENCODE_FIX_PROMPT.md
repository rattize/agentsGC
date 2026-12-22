# OpenCode work package — finish native Stable Audio interoperability

Read AGENTS.md, docs/BACKEND_SPEC.md, docs/ACCEPTANCE_TESTS.md,
docs/IMPLEMENTATION_PLAN.md, audit/a16-live/SHARED_POLICY_ACCEPTANCE.md,
and audit/recheck-011ac66/FINDINGS.md (A16-D02). Preserve shared/strict GPU
policy and every prior regression. The current source and live OpenAPI of
the existing Stable Sound service were independently inspected read-only.
Do not alter or restart that service or the external repository.

Resolve the original specification's service API and the adapter's later
assumptions. Document an exact supported revision and protocol. Prefer
supporting the existing native API in the Studio-owned adapter if possible.
An alternative dedicated compatible service implementation requires explicit
operator authorization and its own versioned deliverable. Do not use temporary
test-only compatibility shims as a production readiness criterion.

- Propose the required contract/specification adjustments through the
  established change process before implementing a conflicting behavior.
- Read the duration limit from the matched, fully authenticated model
  catalogue entry for the native protocol. Validate model identity, pinned
  revision, cache, CUDA and bounds. Keep probe-local qualification,
  monotonic deadlines and publication behavior from the existing regressions.
- Define how native lazy loading fits Adapter.load/run and the Runtime
  deadline, cancellation, GPU ownership and progress semantics. Do not
  fabricate successful model loading, retry uncertain generation requests,
  or treat arbitrary upstream 404 as permission to try a fallback POST.
- Support the documented native artifact shape and actual matched job,
  model/revision, seed, formats and byte count. Retain independent media
  validation, path isolation, bounded transfer/storage, atomic publication
  and local SHA-256 provenance. Native API has no upstream declared digest.
  Do not pretend one is verified or silently relax the existing strict
  digest-checking protocol. Establish the approved distinction between
  native byte/hash provenance and any protocol requiring independent upstream
  digest verification; if upstream integrity evidence is required, implement
  it in a separately authorized compatible service revision.
- Preserve strict/extended protocol behavior and existing regression
  assertions. Add independent native OpenAPI/response fixtures from the
  actual pinned service, including 401, missing or bad bounds, invalid
  metadata, malformed media, cancel, timeout, uncertain acknowledgements and
  revision mismatch. Avoid tests that substitute synthetic endpoints for
  the required real native integration.
- Run the full software gate. Then run an isolated dedicated unmodified
  supported service instance using the existing model cache and shared
  admission policy. Verify real REST/MCP generation, warm reuse, idle
  unload, cancellation, and startup/recovery. Preserve external workloads;
  no existing service changes. Record implementation and evidence separately.
- Prepare model-adapter integration work for Irodori, Kimodo and TRELLIS.2
  only as a separate follow-up; these models have separate dependencies
  and formats and are outside A16-D02's owned scope.

Owned paths: Studio stable-audio adapter, its tests/fixtures, documented
backend/config specification and acceptance record. Core/Runtime changes
require a demonstrated need with clear ownership. External-service edits
require separate authorization.
