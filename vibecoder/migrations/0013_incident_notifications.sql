PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v12;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=13),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,13,product_line FROM schema_metadata_v12;
DROP TABLE schema_metadata_v12;

CREATE TABLE operational_incidents (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    issue_id TEXT NOT NULL REFERENCES issue_workflows(id),
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    category TEXT NOT NULL,
    episode INTEGER NOT NULL CHECK(episode>0),
    state TEXT NOT NULL CHECK(state IN ('OPEN','RESOLVED','SUPERSEDED','CANCELLED')),
    severity TEXT NOT NULL CHECK(severity IN ('INFO','WARNING','ERROR','CRITICAL')),
    public_details_json TEXT NOT NULL DEFAULT '{}',
    opened_at TEXT NOT NULL,
    resolved_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(entity_type,entity_id,category,episode)
);
CREATE UNIQUE INDEX one_open_incident_episode ON operational_incidents(entity_type,entity_id,category)
    WHERE state='OPEN';
CREATE INDEX incident_issue_state ON operational_incidents(issue_id,state,opened_at);
CREATE TRIGGER immutable_incident_identity BEFORE UPDATE OF id,project_id,issue_id,entity_type,entity_id,category,episode,opened_at ON operational_incidents
BEGIN SELECT RAISE(ABORT,'incident identity is immutable'); END;

CREATE TABLE notification_outbox (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES operational_incidents(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    issue_id TEXT NOT NULL REFERENCES issue_workflows(id),
    notification_type TEXT NOT NULL CHECK(notification_type IN ('OPENED','ESCALATED','RECOVERED','ADMINISTRATIVE')),
    generation INTEGER NOT NULL CHECK(generation>0),
    payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    marker TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('PENDING','PUBLISHING','PUBLISHED','WAITING_RETRY','UNKNOWN','FAILED','SUPERSEDED')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    next_attempt_at TEXT,
    external_operation_id TEXT REFERENCES external_operations(id),
    remote_comment_id INTEGER,
    error_category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(incident_id,notification_type,generation)
);
CREATE INDEX notification_delivery ON notification_outbox(state,next_attempt_at,created_at);
CREATE TRIGGER immutable_notification_payload BEFORE UPDATE OF id,incident_id,project_id,issue_id,notification_type,generation,payload,payload_hash,marker,created_at ON notification_outbox
BEGIN SELECT RAISE(ABORT,'notification identity and payload are immutable'); END;

COMMIT;
PRAGMA foreign_keys = ON;
