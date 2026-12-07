PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

ALTER TABLE schema_metadata RENAME TO schema_metadata_v10;
CREATE TABLE schema_metadata (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    schema_version INTEGER NOT NULL CHECK(schema_version=11),
    product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2')
);
INSERT INTO schema_metadata(singleton,schema_version,product_line)
    SELECT singleton,11,product_line FROM schema_metadata_v10;
DROP TABLE schema_metadata_v10;

CREATE TABLE capacity_waits (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES scheduled_jobs(id),
    project_id TEXT REFERENCES projects(id),
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('WORKER_CAPACITY','AGENT_EXCLUSION')),
    reason TEXT NOT NULL,
    required_capabilities_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK(state IN ('WAITING','RECOVERED','CANCELLED')),
    first_detected_at TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    next_check_at TEXT NOT NULL,
    reevaluation_count INTEGER NOT NULL DEFAULT 0 CHECK(reevaluation_count>=0),
    recovered_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX one_active_capacity_wait_per_job
    ON capacity_waits(job_id) WHERE state='WAITING';
CREATE INDEX capacity_waits_state_next ON capacity_waits(state,next_check_at);

CREATE TABLE worker_capacity_reservations (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES scheduled_jobs(id),
    task_id TEXT NOT NULL REFERENCES tasks(id),
    project_id TEXT NOT NULL REFERENCES projects(id),
    agent_id TEXT NOT NULL,
    worker_id TEXT NOT NULL REFERENCES workers(id),
    status TEXT NOT NULL CHECK(status IN ('RESERVED','CONSUMED','RELEASED','CANCELLED')),
    reservation_token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    consumed_at TEXT,
    released_at TEXT,
    release_reason TEXT,
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id)
);
CREATE UNIQUE INDEX one_active_capacity_reservation_per_job
    ON worker_capacity_reservations(job_id) WHERE status='RESERVED';
CREATE UNIQUE INDEX one_active_capacity_reservation_per_agent
    ON worker_capacity_reservations(agent_id) WHERE status='RESERVED';
CREATE INDEX worker_capacity_reservations_worker
    ON worker_capacity_reservations(worker_id,status);

COMMIT;
PRAGMA foreign_keys = ON;
