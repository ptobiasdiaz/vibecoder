PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v13;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=14),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,14,product_line FROM schema_metadata_v13;
DROP TABLE schema_metadata_v13;

ALTER TABLE workflow_publications ADD COLUMN remote_created_at TEXT;

CREATE TABLE temporal_event_holds (
    id TEXT PRIMARY KEY,
    label_event_id TEXT NOT NULL UNIQUE REFERENCES github_label_events(id),
    reason TEXT NOT NULL CHECK(reason IN ('PUBLICATION_EVIDENCE_MISSING','CAUSAL_ORDER_AMBIGUOUS')),
    state TEXT NOT NULL CHECK(state IN ('HELD','RELEASED','OBSOLETE')),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    released_at TEXT
);
CREATE INDEX temporal_event_holds_state ON temporal_event_holds(state,created_at);

CREATE TABLE temporal_diagnostics (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    status TEXT NOT NULL CHECK(status IN ('UNKNOWN','HEALTHY','DEGRADED','UNSAFE')),
    source TEXT NOT NULL,
    observed_at TEXT,
    offset_seconds REAL,
    uncertainty_seconds REAL,
    boot_id TEXT NOT NULL,
    last_discontinuity_seconds REAL,
    updated_at TEXT NOT NULL
);

COMMIT;
PRAGMA foreign_keys = ON;
