# Independent findings — 011ac66

## A16-D01 — shared GPU admission design defect

Status: fixed in 011ac66. Independent source review, focused regressions
and physical NVML/systemd lifecycle probe passed. Shared policy conservatively
checks the full qualified peak plus headroom even for warm reuse, as specified
in the approved change. This may delay a warm job until its idle worker is
released when the available memory is narrow; it is an intentional approved
behavior, not a new finding. All foreign compute contexts remained present.

## A16-D02 — native Stable Sound API differs from the Studio adapter

Severity: High, release blocker for the original MVP's unmodified Stable
Audio integration. Existing audit acceptance explicitly disclosed the mismatch.
This recheck independently confirmed it against the running service's
read-only OpenAPI and local source revision 90d1df2.

- GET /health (HTTP 200) has cuda_available, default_model_cached,
  loaded_model and status. The actual service supplies service_max_duration
  per model in its authenticated GET /models catalogue
  (stablesound-service/services/stable-audio/api.py:133–161).
  Studio parses the limit only from /health
  (studio/backends/stable_audio/__init__.py:642–670 and :773–838).
- The native OpenAPI does not specify POST /models/load. The service starts
  model loading on generation; Studio unconditionally sends a load POST
  (studio/backends/stable_audio/__init__.py:1025). The original BACKEND_SPEC.md
  describes the native service, without such a POST.
- The native Artifact has files[] (format, bytes, path, download_url),
  parameters.seed and model_revision, not artifacts[] with sha256
  (stablesound-service/services/stable-audio/jobs.py:46–70;
  api.py:206–214). The Studio adapter collects artifacts[] or format-keyed
  maps and requires the declared digest
  (studio/backends/stable_audio/__init__.py:1387–1441, :1564–1590).
- The previous A16 driver uses a temporary modified service copy to reconcile
  these mismatches. Its evidence is valid for the lifecycle exercised under
  that compatibility fixture, but the existing native service cannot be
  treated as fully production-compatible.

Reproduction is read-only: GET /health and GET /openapi.json on the existing
loopback service, then compare their public fields and methods with the
adapter. No credentials, existing service generation, or service modification
are required. Both GETs returned 200 in this audit. Actual authenticated
native generation was not run.

Expected: an explicitly supported, pinned service API can complete the
original native workflow in an isolated dedicated instance with no temporary
HTTP shims, while the existing independently used service remains untouched.
The readiness bound, load behavior, metadata/byte integrity, effective seed
and revision need an explicit contract. See OPENCODE_FIX_PROMPT.md.
