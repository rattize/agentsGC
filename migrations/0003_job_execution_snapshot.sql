-- Freeze everything that affects execution at submit time so a queued job is
-- not run against a changed model definition, backend settings or runtime
-- profile.  Only digests and runtime identity are stored; backend settings may
-- contain credentials and are never copied into the job row.
--
-- Rows accepted before this migration keep NULL and adopt the current
-- configuration at claim time.

ALTER TABLE jobs ADD COLUMN execution_snapshot_json TEXT;
ALTER TABLE jobs ADD COLUMN snapshot_fingerprint TEXT;
