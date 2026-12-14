# Remediation W3 — Assets, body limits, storage, provenance, GC

You are the Core storage/assets remediation agent. Work only in the assigned
worktree. Read `audit/OPENCODE_FIX_PROMPT.md`, `audit/FINDINGS.md` (CS-06,
CS-07, CS-08, CS-12, CS-16), `audit/REMEDIATION_PLAN.md` (W3),
`audit/TEST_RESULTS.md`, `docs/{ASSET_SPEC,SECURITY,API_SPEC}.md`.

Owned paths: `studio/api/{assets,bodies,errors}.py`,
`studio/core/{assets,media}.py`, `studio/storage/`, and the corresponding
`tests/core/` files (storage/assets/media/body tests).

Forbidden: `studio/core/{jobs,dispatch,container,registry,db}.py`,
`studio/app.py`, `studio/runtime/`, `studio/backends/`, `web/`, `mcp/`,
`tests/runtime/`, `tests/backends/`, `tests/integration/`, `contracts/`,
`audit/`, `docs/`, `config/`, `migrations/`.

The W1 work (claim/cancel/commit boundary) is landing in parallel. Keep your
changes behind the existing interfaces; if a jobs.py change is required, report
it to the lead instead of editing it.

## CS-06 — validate real bytes before registration (P1)

- Generated artifacts: after `ObjectStore.collect` copies the candidate into a
  Core-owned private copy, determine format/MIME from the bytes and validate:
  - PNG: signature, IHDR, CRC per chunk, IDAT decompresses, dimensions/limits;
  - WAV: RIFF/WAVE, PCM16, `data` chunk size equals the actual payload;
  - GLB: `glTF` magic, version 2, declared length matches, JSON chunk parses,
    BIN chunk bounds valid, no external `uri`, only approved extensions
    (`extensionsRequired` allowlist empty unless explicitly approved);
  - voxel JSON: schema, dimensions/voxel_size, cell bounds, duplicate cells.
- Reject mismatches between the candidate's declared `format`/`media_type` and
  the detected bytes. Derive inspection metadata (bytes, sha256, dimensions,
  duration, sample rate, primitive count, occupancy) from the validated copy,
  never from adapter-supplied metadata. Reject adapter metadata keys that
  collide with Core-owned fields.
- Import: full validation (not just the header), MIME from bytes, declared
  size vs actual bytes; a header-only/truncated PNG must be 422/415, never 201.
- On read, if a registered object is missing or fails validation, return a
  safe error and write an `asset_missing`/`asset_corrupt` audit row; do not
  stream unvalidated bytes. Range and full reads must use the same stable
  opened FD and byte source.

## CS-07 — bounded streaming intake (P1)

- Replace `await request.body()` for JSON and uploads with a bounded reader:
  read ASGI frames, count bytes, stop reading and return `413 TOO_LARGE` when
  the configured cap is exceeded (do not buffer the rest).
- Uploads stream into an isolated temp file under the data root (mode 0600),
  with a concurrency budget (semaphore) and the existing size/quota checks;
  clean the temp file on disconnect, framing error, size failure or disk-full.
- Enforce the per-principal import rate limit **before** hashing/storing, and
  the queue/body limits before expensive work.
- Keep JSON parsing strict (no NaN/Infinity) and the contract error envelope.

## CS-08 — stable directory/file handles and private inputs (P1)

- Artifact collection: open the staging directory once, walk each component
  with `O_NOFOLLOW`/`O_DIRECTORY`, `fstat` the opened FD (regular file,
  `st_nlink == 1`, expected owner/mode), and copy from the FD. Never re-open a
  path after `lstat`/`resolve`.
- Inputs: give the managed worker a private read-only copy (per-job input
  directory, files mode 0400) instead of the object-store path; the worker
  must not be able to modify originals. Clean the copies after finish.
- Delivery: open the object FD when authorisation succeeds and stream from
  that FD; a concurrent delete must not change the bytes being served.

## CS-12 — physical reclamation and tombstone capacity (P1)

- On DELETE, tombstone in the DB, then unlink the object after in-flight
  streams finish (track open readers) and retry on restart. Keep provenance
  rows and parent links. Repeated delete stays 204; list/get stay 404.
- Remove tombstoned asset IDs from inspection preview lists.
- Define quarantine retention (max bytes/age) and enforce it; include
  tombstoned/unreferenced objects in the capacity accounting so deletion frees
  space. A failed rename/fsync must not leave an unregistered file that is
  never reclaimed.
- Startup recovery reclaims pending deletions and orphan/quarantine files.

## CS-16 — provenance and mock inheritance (P2)

- Generated assets must link to the job's input assets (same project) via
  `parent_asset_ids`, in addition to in-result parent paths. Preserve the link
  after a parent is tombstoned; reject/ignore cross-project or unknown inputs
  explicitly (record, do not silently drop).
- Inherit `mock=true` when any input is mock, even for a non-mock model.
- Preview assets keep their parent link; inspection exposes only registered,
  non-tombstoned previews.

## Regression tests

- Header-only/truncated/corrupt PNG/WAV/GLB/voxel import and generated output;
  mislabeled MIME/format; adapter metadata spoofing (bytes/hash/sha); external
  GLB URI and unapproved extension; invalid OGG.
- Low ASGI frame caps (JSON and upload), chunked without Content-Length,
  disconnect mid-upload, concurrent upload budget, disk-full.
- Symlink/hardlink swap during collection, directory traversal, inode swap.
- Delete while streaming (bytes remain correct), delete frees capacity, retry
  after restart, preview removal, parent link after delete.
- Provenance: generated from existing inputs, multiple parents, mock input,
  cross-project rejection, unknown parent paths.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass. Commit on
`fix/w3-storage`. Report base/HEAD, files, commands, pass/fail, any required
jobs.py/container change, and open issues.
