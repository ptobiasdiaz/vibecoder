PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v14;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=15),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,15,product_line FROM schema_metadata_v14;
DROP TABLE schema_metadata_v14;

CREATE TABLE runtime_result_handoffs (
    id TEXT PRIMARY KEY,
    format_version INTEGER NOT NULL CHECK(format_version=1),
    execution_id TEXT NOT NULL UNIQUE REFERENCES provider_executions(id),
    attempt_id TEXT REFERENCES workflow_attempts(id),
    session_id TEXT NOT NULL REFERENCES provider_sessions(id),
    worker_id TEXT NOT NULL REFERENCES workers(id),
    workspace_id TEXT REFERENCES workspaces(id),
    lease_id TEXT REFERENCES agent_execution_leases(id),
    fencing_generation INTEGER CHECK(fencing_generation IS NULL OR fencing_generation>0),
    confirmed_phase TEXT NOT NULL CHECK(confirmed_phase='RESULT_CAPTURED'),
    runtime_outcome TEXT NOT NULL CHECK(runtime_outcome IN ('SUCCEEDED','FAILED','CANCELLED','WAITING_AUTH','WAITING_QUOTA','UNSUPPORTED')),
    provider_reference TEXT,
    result_json TEXT NOT NULL,
    termination_json TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT NOT NULL,
    import_state TEXT NOT NULL CHECK(import_state IN ('IMPORTED','ACKNOWLEDGED','CONFLICT')),
    captured_at TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    acknowledged_at TEXT,
    CHECK((import_state='ACKNOWLEDGED')=(acknowledged_at IS NOT NULL))
);
CREATE INDEX runtime_result_handoffs_state ON runtime_result_handoffs(import_state,imported_at);

CREATE TABLE execution_phase_evidence (
    id TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL REFERENCES provider_executions(id),
    sequence INTEGER NOT NULL CHECK(sequence>0),
    phase TEXT NOT NULL CHECK(phase IN ('VALIDATION','WORKSPACE_PREPARE','LAUNCH_REQUESTED','RUNTIME_STARTED','RUNTIME_COMPLETED','RESULT_CAPTURED','WORKSPACE_RESTORE','RESULT_DELIVERY','DAEMON_CONSOLIDATION')),
    evidence_state TEXT NOT NULL CHECK(evidence_state IN ('CONFIRMED','FAILED','UNKNOWN')),
    category TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(execution_id,sequence),
    UNIQUE(execution_id,phase,evidence_state,content_hash)
);
CREATE INDEX execution_phase_evidence_execution ON execution_phase_evidence(execution_id,sequence);

CREATE TABLE workspace_restorations (
    id TEXT PRIMARY KEY,
    handoff_id TEXT NOT NULL REFERENCES runtime_result_handoffs(id),
    execution_id TEXT NOT NULL REFERENCES provider_executions(id),
    workspace_id TEXT NOT NULL REFERENCES workspaces(id),
    generation INTEGER NOT NULL CHECK(generation>0),
    state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','SUCCEEDED','FAILED','UNKNOWN')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
    error_category TEXT,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    completed_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(handoff_id,generation),
    CHECK((state='SUCCEEDED')=(completed_at IS NOT NULL))
);
CREATE INDEX workspace_restorations_state ON workspace_restorations(state,updated_at);

COMMIT;
PRAGMA foreign_keys = ON;
