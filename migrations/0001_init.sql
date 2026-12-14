-- Creation Studio initial schema (SQLite, WAL).
-- See docs/DATABASE_SPEC.md.  All timestamps are RFC 3339 UTC strings.

CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE principals (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('operator', 'agent')),
    scopes_json TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE project_memberships (
    project_id TEXT NOT NULL REFERENCES projects(id),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    PRIMARY KEY (project_id, principal_id)
);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL REFERENCES principals(id),
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX sessions_principal ON sessions(principal_id);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    principal_id TEXT NOT NULL REFERENCES principals(id),
    accept_seq INTEGER NOT NULL UNIQUE,
    model_id TEXT NOT NULL,
    model_version TEXT NOT NULL,
    model_digest TEXT NOT NULL,
    model_json TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    modality TEXT NOT NULL,
    mock INTEGER NOT NULL CHECK (mock IN (0, 1)),
    lane TEXT NOT NULL CHECK (lane IN ('gpu', 'cpu', 'remote')),
    state TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'interactive')),
    priority_rank INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    wait_reason TEXT,
    progress_json TEXT NOT NULL,
    error_json TEXT,
    parameters_json TEXT NOT NULL,
    request_json TEXT NOT NULL,
    input_count INTEGER NOT NULL DEFAULT 0,
    fence TEXT,
    timeout_seconds INTEGER NOT NULL,
    wait_deadline_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX jobs_lane ON jobs(lane, state, priority_rank, accept_seq);
CREATE INDEX jobs_project ON jobs(project_id, accept_seq DESC);
CREATE INDEX jobs_state ON jobs(state);
CREATE UNIQUE INDEX jobs_fence ON jobs(fence) WHERE fence IS NOT NULL;

CREATE TABLE assets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    job_id TEXT REFERENCES jobs(id),
    ordinal INTEGER,
    model_id TEXT,
    model_version TEXT,
    model_revision TEXT,
    origin TEXT NOT NULL CHECK (origin IN ('mock', 'generated', 'imported', 'derived')),
    mock INTEGER NOT NULL CHECK (mock IN (0, 1)),
    role TEXT NOT NULL CHECK (role IN ('source', 'derived', 'preview')),
    modality TEXT NOT NULL,
    prompt TEXT,
    seed INTEGER,
    parameters_json TEXT NOT NULL,
    format TEXT NOT NULL,
    media_type TEXT NOT NULL,
    bytes INTEGER NOT NULL CHECK (bytes > 0),
    sha256 TEXT NOT NULL,
    filename TEXT NOT NULL,
    storage_key TEXT NOT NULL UNIQUE,
    tombstone_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (job_id, ordinal)
);

CREATE INDEX assets_project ON assets(project_id, created_at, id);
CREATE INDEX assets_job ON assets(job_id, ordinal);

CREATE TABLE job_inputs (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL REFERENCES assets(id),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (job_id, ordinal),
    UNIQUE (job_id, asset_id)
);

CREATE INDEX job_inputs_asset ON job_inputs(asset_id);

CREATE TABLE slots (
    slot_id TEXT PRIMARY KEY,
    lane TEXT NOT NULL CHECK (lane IN ('gpu', 'cpu', 'remote')),
    job_id TEXT UNIQUE REFERENCES jobs(id),
    fence TEXT UNIQUE,
    CHECK ((job_id IS NULL) = (fence IS NULL))
);

CREATE TABLE lane_policy (
    lane TEXT PRIMARY KEY CHECK (lane IN ('gpu', 'cpu', 'remote')),
    interactive_streak INTEGER NOT NULL DEFAULT 0 CHECK (interactive_streak >= 0)
);

INSERT INTO slots(slot_id, lane) VALUES
    ('gpu:0', 'gpu'),
    ('cpu:0', 'cpu'),
    ('cpu:1', 'cpu'),
    ('remote:0', 'remote');

INSERT INTO lane_policy(lane, interactive_streak) VALUES
    ('gpu', 0),
    ('cpu', 0),
    ('remote', 0);

CREATE TABLE idempotency (
    principal_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    key TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    job_id TEXT REFERENCES jobs(id),
    asset_id TEXT REFERENCES assets(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (principal_id, operation, key),
    CHECK ((job_id IS NULL) <> (asset_id IS NULL))
);

CREATE TABLE asset_parents (
    asset_id TEXT NOT NULL REFERENCES assets(id),
    parent_asset_id TEXT NOT NULL REFERENCES assets(id),
    PRIMARY KEY (asset_id, parent_asset_id),
    CHECK (asset_id <> parent_asset_id)
);

CREATE TABLE asset_tags (
    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (asset_id, tag)
);

CREATE INDEX asset_tags_tag ON asset_tags(tag);

CREATE TABLE asset_inspections (
    asset_id TEXT PRIMARY KEY REFERENCES assets(id),
    metadata_json TEXT NOT NULL,
    previews_json TEXT NOT NULL DEFAULT '[]'
);

-- Operational audit trail.  Never contains prompts, credentials or host paths.
CREATE TABLE audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    principal_id TEXT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX audit_log_kind ON audit_log(kind, seq DESC);
