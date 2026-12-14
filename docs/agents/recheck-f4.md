# Recheck F4 — storage capacity and PNG scanlines (R06, R08)

Work only in the assigned worktree. Read `AGENTS.md`,
`docs/{ASSET_SPEC,SECURITY,API_SPEC}.md`,
`audit/recheck-58e1d50/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md`,
`audit/recheck-58e1d50/verify.py`, `docs/REMEDIATION_PROGRESS.md`, and the
existing storage/media code.

Owned paths: `studio/storage/`, `studio/core/media.py`,
`studio/api/assets.py`, `tests/core/` (storage/media/body tests only).
Do not edit `studio/core/{jobs,dispatch,container,registry,db,assets}.py`,
`studio/app.py`, `studio/runtime/`, `studio/backends/`, `web/`, `mcp/`,
`contracts/`, `audit/`, `docs/`, `config/`, `migrations/`.

## R06 — shared capacity reservation

The current `_check_capacity` then write sequence lets concurrent writers pass
the same quota check.  Implement a single reservation ledger in `ObjectStore`:

- A thread-safe reserved-byte counter (and a token/context manager) checked
  against `store_bytes - reserve_bytes` and free disk before a write starts.
- Use it for `put_bytes`, `put_file`, `collect` (all object bytes before any
  copy), upload intake (`new_upload_temp`/`_receive_upload`, including chunked
  uploads with no Content-Length), and private input copies.  A reservation
  must be held while the bytes exist and released on success, error, discard,
  disconnect and staging cleanup.  Do not double-count bytes that are already
  in `usage()`; define usage to include objects, quarantine, staging, incoming
  and pending markers, and reserve only the *new* bytes.
- `private_inputs` reservations must be held until `cleanup_inputs` /
  `cleanup_staging` / `cleanup_all_staging`; upload reservations until the
  upload temp is discarded; collection reservations until the object is
  placed or discarded.
- On over-cap, raise `StorageError("DISK_FULL", ...)` so the API returns
  `503 DISK_FULL`; keep existing bytes intact and leave no temp/partial file.
- Startup recovery must release/clean any stale reservations and reclaim
  pending/incoming files.

Regressions with a very small budget: two concurrent `put_bytes` where only
one fits → exactly one saved, usage <= limit; concurrent uploads (declared and
chunked) where one exceeds → 413/503 as the contract requires, no partial
object; generated `collect` and upload mixed concurrently; a failure returns
the reservation; restart reclaims incoming/staging.  Keep the existing
delete/GC/provenance behavior.

## R08 — validate PNG image data, not only the container

`_inspect_png` checks signature/IHDR/chunk CRC/zlib eof but accepts a PNG whose
decompressed image stream has no scanlines.  Validate the actual layout:

- Compute channels from colour type, bits per pixel, row bytes
  `ceil(width * bits_per_pixel / 8)`, and expected scanline bytes including the
  per-row filter byte.  Support non-interlaced and Adam7 interlaced layouts;
  reject unsupported/invalid combinations explicitly.
- Stream the decompressed data with a bounded buffer: validate every filter
  byte is 0–4, require exactly the expected number of rows and bytes, and
  reject empty/short/extra scanlines.  Keep the existing decompression limit.
- Reject a 1×1 RGB PNG with an empty IDAT (the audit case), short rows, extra
  rows, invalid filter bytes, and a valid normal PNG must still import.
- Return inspection metadata from the validated bytes as before.

Regressions in `tests/core/test_media_validation.py` (or a new file) for the
empty stream, short row, extra row, invalid filter, valid non-interlaced, and
a small valid interlaced PNG if you can construct one without external tools.
Keep header-only/truncated/CRC tests green.

## Verification

`uv run pytest tests/core -q` and `uv run pytest -q` must pass.  Commit on
`fix/r4-storage` in logical commits.  Report base/HEAD, files, commands,
pass/fail, finding evidence, and any interface F3 (publish/capacity) must use.
