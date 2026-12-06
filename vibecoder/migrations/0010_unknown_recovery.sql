PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v9;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=10),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,10,product_line FROM schema_metadata_v9;
DROP TABLE schema_metadata_v9;

CREATE TABLE administrative_resolutions (
    id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL UNIQUE,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('TASK','SESSION')),
    entity_id TEXT NOT NULL,
    project_id TEXT REFERENCES projects(id),
    task_id TEXT REFERENCES tasks(id),
    attempt_id TEXT REFERENCES workflow_attempts(id),
    run_id TEXT REFERENCES task_runs(id),
    session_id TEXT REFERENCES provider_sessions(id),
    lease_id TEXT REFERENCES agent_execution_leases(id),
    worker_id TEXT REFERENCES workers(id),
    actor TEXT NOT NULL,
    resolution TEXT NOT NULL CHECK(resolution IN ('RETRY','FAIL','CANCEL','INVALIDATE_SESSION')),
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 1000),
    status TEXT NOT NULL CHECK(status IN ('PENDING','APPLIED','REJECTED','UNKNOWN')),
    uncertainty_residual INTEGER NOT NULL CHECK(uncertainty_residual IN (0,1)),
    state_before_json TEXT NOT NULL,
    state_after_json TEXT,
    generation_before INTEGER,
    generation_after INTEGER,
    effects_json TEXT NOT NULL DEFAULT '{}',
    error_category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX administrative_resolutions_entity
    ON administrative_resolutions(entity_type,entity_id,created_at);
CREATE UNIQUE INDEX one_pending_administrative_resolution
    ON administrative_resolutions(entity_type,entity_id) WHERE status='PENDING';

CREATE TABLE administrative_resolution_checks (
    id TEXT PRIMARY KEY,
    resolution_id TEXT NOT NULL REFERENCES administrative_resolutions(id),
    ordinal INTEGER NOT NULL CHECK(ordinal>=0),
    check_kind TEXT NOT NULL,
    evidence_state TEXT NOT NULL CHECK(evidence_state IN ('CONFIRMED','NOT_CONFIRMED','UNKNOWN','NOT_APPLICABLE')),
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    identity TEXT,
    generation INTEGER,
    scope TEXT,
    reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(resolution_id,ordinal)
);
CREATE TRIGGER immutable_resolution_check_update BEFORE UPDATE ON administrative_resolution_checks
BEGIN SELECT RAISE(ABORT,'administrative resolution checks are immutable'); END;
CREATE TRIGGER immutable_resolution_check_delete BEFORE DELETE ON administrative_resolution_checks
BEGIN SELECT RAISE(ABORT,'administrative resolution checks are immutable'); END;
CREATE TRIGGER immutable_resolution_identity BEFORE UPDATE OF
    id,request_key,entity_type,entity_id,project_id,task_id,attempt_id,run_id,
    session_id,lease_id,worker_id,actor,resolution,reason,created_at
    ON administrative_resolutions
BEGIN SELECT RAISE(ABORT,'administrative resolution identity is immutable'); END;

COMMIT;
PRAGMA foreign_keys = ON;
