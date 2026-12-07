PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v11;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=12),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,12,product_line FROM schema_metadata_v11;
DROP TABLE schema_metadata_v11;

CREATE TABLE planning_validation_operations (
    id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES issue_workflows(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    request_digest TEXT NOT NULL,
    catalog_digest TEXT NOT NULL,
    catalog_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN
        ('GENERATING','CORRECTION_PENDING','VALIDATED','FAILED','UNKNOWN','CANCELLED')),
    correction_count INTEGER NOT NULL DEFAULT 0 CHECK(correction_count BETWEEN 0 AND 1),
    max_corrections INTEGER NOT NULL DEFAULT 1 CHECK(max_corrections=1),
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    invalid_proposal_json TEXT,
    plan_revision_id TEXT REFERENCES plan_revisions(id),
    failure_category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX one_active_planning_validation_per_issue
    ON planning_validation_operations(issue_id)
    WHERE state IN ('GENERATING','CORRECTION_PENDING');
CREATE INDEX planning_validation_issue_history
    ON planning_validation_operations(issue_id,created_at,id);

CREATE TABLE planning_validation_proposals (
    id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL REFERENCES planning_validation_operations(id),
    ordinal INTEGER NOT NULL CHECK(ordinal IN (1,2)),
    workflow_attempt_id TEXT NOT NULL REFERENCES workflow_attempts(id),
    provider_execution_id TEXT REFERENCES provider_executions(id),
    status TEXT NOT NULL CHECK(status IN ('VALID','INVALID','UNKNOWN')),
    proposal_json TEXT,
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    UNIQUE(operation_id,ordinal),
    UNIQUE(workflow_attempt_id)
);

ALTER TABLE conversation_requests ADD COLUMN planning_correction_count INTEGER NOT NULL DEFAULT 0
    CHECK(planning_correction_count BETWEEN 0 AND 1);
ALTER TABLE conversation_requests ADD COLUMN planning_diagnostics_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE conversation_requests ADD COLUMN invalid_plan_json TEXT;
ALTER TABLE conversation_requests ADD COLUMN planning_context_json TEXT;

COMMIT;
PRAGMA foreign_keys = ON;
