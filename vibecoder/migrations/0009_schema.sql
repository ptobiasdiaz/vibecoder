PRAGMA foreign_keys = ON;

CREATE TABLE schema_metadata (singleton INTEGER PRIMARY KEY CHECK(singleton=1), schema_version INTEGER NOT NULL CHECK(schema_version=9), product_line TEXT NOT NULL CHECK(product_line='vibecoder-0.0.2'));
INSERT INTO schema_metadata VALUES (1, 9, 'vibecoder-0.0.2');
CREATE TABLE installation (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE github_identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), github_user_id INTEGER NOT NULL CHECK(github_user_id>0), login TEXT NOT NULL, credential_ref TEXT NOT NULL REFERENCES secret_metadata(id), status TEXT NOT NULL CHECK(status IN ('ONLINE','OFFLINE','AUTH_FAILED')), configured_at TEXT NOT NULL, checked_at TEXT NOT NULL, diagnosis_json TEXT NOT NULL DEFAULT '{}', consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_failures>=0), next_check_at TEXT);
CREATE TABLE secret_metadata (id TEXT PRIMARY KEY, kind TEXT NOT NULL, storage_ref TEXT NOT NULL UNIQUE, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE audit_events (id TEXT PRIMARY KEY, actor TEXT NOT NULL, operation TEXT NOT NULL, target_type TEXT NOT NULL, target_id TEXT, result TEXT NOT NULL, detail_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);

CREATE TABLE github_repositories (id TEXT PRIMARY KEY, github_id INTEGER NOT NULL UNIQUE CHECK(github_id>0), node_id TEXT UNIQUE, owner_login TEXT NOT NULL, name TEXT NOT NULL, canonical_name TEXT NOT NULL UNIQUE COLLATE NOCASE, default_branch TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE, repository_id TEXT NOT NULL UNIQUE REFERENCES github_repositories(id), base_branch TEXT NOT NULL, remote_sha TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('ENABLED','DISABLED','BLOCKED')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX project_name_lookup ON projects(name COLLATE NOCASE);
CREATE TABLE project_authorized_users (project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE, github_user_id INTEGER NOT NULL CHECK(github_user_id>0), login TEXT NOT NULL, authorized_at TEXT NOT NULL, authorized_by TEXT, PRIMARY KEY(project_id, github_user_id));
CREATE TRIGGER preserve_last_project_user BEFORE DELETE ON project_authorized_users WHEN (SELECT count(*) FROM project_authorized_users WHERE project_id=OLD.project_id)=1 BEGIN SELECT RAISE(ABORT, 'cannot remove last authorized user'); END;
CREATE TABLE project_registration_operations (id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id), idempotency_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK(status IN ('PREPARING','COMPLETED','FAILED')), repository_snapshot_json TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE workspaces (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), purpose TEXT NOT NULL, path TEXT NOT NULL UNIQUE, base_branch TEXT NOT NULL, base_sha TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE plugins (id TEXT NOT NULL, version TEXT NOT NULL, provider TEXT NOT NULL, descriptor_json TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(id, version));
CREATE TABLE plugin_installations (id TEXT PRIMARY KEY, plugin_id TEXT NOT NULL, plugin_version TEXT NOT NULL, status TEXT NOT NULL, installation_path TEXT, digest TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, FOREIGN KEY(plugin_id,plugin_version) REFERENCES plugins(id,version));
CREATE TABLE workers (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, plugin_id TEXT NOT NULL, plugin_version TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('INSTALLING','AUTHENTICATION_REQUIRED','VERIFYING','READY','UNAVAILABLE','DISABLED','ERROR','DRAINING','RETIRED')), config_json TEXT NOT NULL DEFAULT '{}', storage_path TEXT NOT NULL UNIQUE, concurrency_limit INTEGER NOT NULL CHECK(concurrency_limit>0), active_executions INTEGER NOT NULL DEFAULT 0 CHECK(active_executions>=0 AND active_executions<=concurrency_limit), last_checked_at TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, FOREIGN KEY(plugin_id,plugin_version) REFERENCES plugins(id,version));
CREATE TABLE worker_approval_policies (worker_id TEXT PRIMARY KEY REFERENCES workers(id) ON DELETE CASCADE, policy TEXT NOT NULL CHECK(policy IN ('autonomous','manual')), updated_at TEXT NOT NULL);
CREATE TABLE worker_capabilities (worker_id TEXT NOT NULL REFERENCES workers(id) ON DELETE CASCADE, capability TEXT NOT NULL, verified_at TEXT NOT NULL, PRIMARY KEY(worker_id, capability));
CREATE TABLE worker_secret_references (worker_id TEXT NOT NULL REFERENCES workers(id) ON DELETE CASCADE, secret_id TEXT NOT NULL REFERENCES secret_metadata(id), purpose TEXT NOT NULL, PRIMARY KEY(worker_id, secret_id, purpose));
CREATE TABLE worker_probes (id TEXT PRIMARY KEY, worker_id TEXT NOT NULL REFERENCES workers(id), status TEXT NOT NULL, capabilities_json TEXT NOT NULL, error_category TEXT, checked_at TEXT NOT NULL);
CREATE TABLE worker_runtime_identities (worker_id TEXT PRIMARY KEY REFERENCES workers(id) ON DELETE CASCADE, unix_user TEXT NOT NULL UNIQUE, isolation_kind TEXT NOT NULL, verified_at TEXT NOT NULL);
CREATE TABLE worker_registration_operations (id TEXT PRIMARY KEY, worker_id TEXT REFERENCES workers(id), operation_key TEXT NOT NULL UNIQUE, phase TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('RUNNING','SUCCEEDED','FAILED')), error_category TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE worker_authentication_operations (id TEXT PRIMARY KEY, worker_id TEXT NOT NULL REFERENCES workers(id), status TEXT NOT NULL CHECK(status IN ('RUNNING','SUCCEEDED','FAILED','CANCELLED','INTERRUPTED')), public_json TEXT NOT NULL DEFAULT '{}', error_category TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE worker_retirements (
    id TEXT PRIMARY KEY,
    worker_id TEXT NOT NULL UNIQUE REFERENCES workers(id),
    requested_by TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('WAITING','CLEANING','BLOCKED','COMPLETED')),
    phase TEXT NOT NULL CHECK(phase IN ('REQUESTED','WAITING_FOR_OPERATIONS','INVALIDATING_NATIVE_RESOURCES','REMOVING_PRIVATE_RESOURCES','FINALIZING','COMPLETED')),
    blockers_json TEXT NOT NULL DEFAULT '[]',
    last_error_category TEXT,
    requested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    CHECK((state='COMPLETED')=(completed_at IS NOT NULL))
);
CREATE INDEX worker_retirements_pending ON worker_retirements(state,updated_at);
CREATE TABLE worker_retirement_steps (
    id TEXT PRIMARY KEY,
    retirement_id TEXT NOT NULL REFERENCES worker_retirements(id),
    phase TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('INTENDED','RUNNING','SUCCEEDED','FAILED','UNKNOWN')),
    evidence_json TEXT NOT NULL DEFAULT '{}',
    error_category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(retirement_id,phase)
);

CREATE TABLE agents (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    identifier TEXT NOT NULL COLLATE BINARY,
    kind TEXT NOT NULL CHECK(kind IN ('MAIN','SPECIALIST')),
    status TEXT NOT NULL CHECK(status IN ('ACTIVE','ARCHIVED')),
    instruction_path TEXT NOT NULL,
    current_revision INTEGER NOT NULL CHECK(current_revision>0),
    origin_kind TEXT NOT NULL CHECK(origin_kind IN ('PROJECT_REGISTRATION','APPROVED_PLAN','INTERNAL')),
    origin_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id,identifier),
    UNIQUE(id,project_id),
    CHECK((kind='MAIN')=(identifier='main')),
    CHECK(kind<>'MAIN' OR status='ACTIVE'),
    FOREIGN KEY(id,current_revision) REFERENCES agent_definition_revisions(agent_id,revision) DEFERRABLE INITIALLY DEFERRED
);
CREATE UNIQUE INDEX one_main_agent_per_project ON agents(project_id) WHERE kind='MAIN';
CREATE TABLE agent_definition_revisions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    revision INTEGER NOT NULL CHECK(revision>0),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    responsibilities_json TEXT NOT NULL,
    exclusions_json TEXT NOT NULL,
    instruction_path TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(agent_id,revision)
);
CREATE TRIGGER immutable_agent_definition_update BEFORE UPDATE ON agent_definition_revisions BEGIN SELECT RAISE(ABORT,'agent definition revisions are immutable'); END;
CREATE TRIGGER immutable_agent_definition_delete BEFORE DELETE ON agent_definition_revisions BEGIN SELECT RAISE(ABORT,'agent definition revisions are immutable'); END;
CREATE TRIGGER immutable_agent_identity BEFORE UPDATE OF id,project_id,identifier,kind,instruction_path,origin_kind,origin_json,created_at ON agents BEGIN SELECT RAISE(ABORT,'agent identity is immutable'); END;
CREATE TRIGGER preserve_main_agent BEFORE DELETE ON agents WHEN OLD.kind='MAIN' BEGIN SELECT RAISE(ABORT,'main agent cannot be deleted'); END;
CREATE TRIGGER preserve_agent_history BEFORE DELETE ON agents WHEN OLD.kind='SPECIALIST' BEGIN SELECT RAISE(ABORT,'agents must be archived, not deleted'); END;
CREATE TABLE agent_lifecycle_events (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    operation TEXT NOT NULL CHECK(operation IN ('CREATE','ARCHIVE','REACTIVATE')),
    from_status TEXT CHECK(from_status IN ('ACTIVE','ARCHIVED')),
    to_status TEXT NOT NULL CHECK(to_status IN ('ACTIVE','ARCHIVED')),
    provenance_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER immutable_agent_lifecycle_update BEFORE UPDATE ON agent_lifecycle_events BEGIN SELECT RAISE(ABORT,'agent lifecycle events are immutable'); END;
CREATE TRIGGER immutable_agent_lifecycle_delete BEFORE DELETE ON agent_lifecycle_events BEGIN SELECT RAISE(ABORT,'agent lifecycle events are immutable'); END;

-- Provider-neutral, agent-owned conversation history.  Provider session and
-- worker references are deliberately metadata rather than ownership keys.
CREATE TABLE agent_conversations (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    issue_number INTEGER,
    plan_revision_id TEXT,
    task_id TEXT,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    UNIQUE(agent_id,operation_key),
    UNIQUE(id,agent_id,project_id),
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id)
);
CREATE INDEX agent_conversations_issue ON agent_conversations(project_id,issue_number,last_activity_at);
CREATE INDEX agent_conversations_task ON agent_conversations(task_id,last_activity_at);

CREATE TABLE agent_conversation_turns (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    agent_revision INTEGER NOT NULL CHECK(agent_revision>0),
    issue_number INTEGER,
    plan_revision_id TEXT,
    task_id TEXT,
    attempt_id TEXT,
    execution_id TEXT UNIQUE,
    worker_id TEXT,
    provider TEXT NOT NULL,
    requested_model TEXT,
    effective_model TEXT,
    native_session_ref TEXT,
    native_turn_ref TEXT,
    lease_id TEXT,
    fencing_generation INTEGER CHECK(fencing_generation IS NULL OR fencing_generation>0),
    continuity_mode TEXT CHECK(continuity_mode IS NULL OR continuity_mode IN ('INITIAL','RESUME','RECONSTRUCT')),
    native_handle_id TEXT,
    reconstruction_manifest_id TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER CHECK(duration_ms IS NULL OR duration_ms>=0),
    outcome TEXT CHECK(outcome IS NULL OR outcome IN ('SUCCEEDED','FAILED','CANCELLED','UNKNOWN','WAITING_AUTH','WAITING_QUOTA','UNSUPPORTED')),
    capture_status TEXT NOT NULL CHECK(capture_status IN ('IN_PROGRESS','COMPLETE','INCOMPLETE','UNKNOWN')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(conversation_id,agent_id,project_id) REFERENCES agent_conversations(id,agent_id,project_id),
    FOREIGN KEY(agent_id,agent_revision) REFERENCES agent_definition_revisions(agent_id,revision)
);
CREATE INDEX agent_turns_agent ON agent_conversation_turns(agent_id,started_at,id);
CREATE INDEX agent_turns_issue ON agent_conversation_turns(project_id,issue_number,started_at,id);
CREATE INDEX agent_turns_task ON agent_conversation_turns(task_id,started_at,id);
CREATE INDEX agent_turns_attempt ON agent_conversation_turns(attempt_id,started_at,id);
CREATE INDEX agent_turns_incomplete ON agent_conversation_turns(capture_status,started_at);

CREATE TABLE agent_history_events (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    turn_id TEXT,
    agent_sequence INTEGER NOT NULL CHECK(agent_sequence>0),
    turn_sequence INTEGER CHECK(turn_sequence IS NULL OR turn_sequence>0),
    event_type TEXT NOT NULL CHECK(event_type IN ('TURN_STARTED','PROMPT','INSTRUCTIONS','RESPONSE','TOOL_REQUESTED','TOOL_STARTED','TOOL_RESULT','FILE_CHANGE','APPROVAL_REQUESTED','APPROVAL_DECIDED','ERROR','METRICS','TURN_FINISHED','INTERRUPTED','UNKNOWN_EVENT')),
    origin TEXT NOT NULL CHECK(origin IN ('VIBECODER','PROVIDER','RECOVERY')),
    observed_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    correlation_json TEXT NOT NULL DEFAULT '{}',
    provider_event_type TEXT,
    deduplication_key TEXT,
    content_status TEXT NOT NULL CHECK(content_status IN ('COMPLETE','TRUNCATED','OMITTED')),
    original_size INTEGER CHECK(original_size IS NULL OR original_size>=0),
    stored_size INTEGER NOT NULL CHECK(stored_size>=0),
    redacted INTEGER NOT NULL CHECK(redacted IN (0,1)),
    redaction_count INTEGER NOT NULL DEFAULT 0 CHECK(redaction_count>=0),
    UNIQUE(agent_id,agent_sequence),
    UNIQUE(turn_id,turn_sequence),
    UNIQUE(turn_id,deduplication_key),
    FOREIGN KEY(conversation_id,agent_id,project_id) REFERENCES agent_conversations(id,agent_id,project_id),
    FOREIGN KEY(turn_id) REFERENCES agent_conversation_turns(id)
);
CREATE INDEX agent_events_conversation ON agent_history_events(conversation_id,agent_sequence);
CREATE INDEX agent_events_turn ON agent_history_events(turn_id,turn_sequence);
CREATE TRIGGER immutable_agent_history_event_update BEFORE UPDATE ON agent_history_events BEGIN SELECT RAISE(ABORT,'agent history events are immutable'); END;
CREATE TRIGGER immutable_agent_history_event_delete BEFORE DELETE ON agent_history_events BEGIN SELECT RAISE(ABORT,'agent history events are immutable'); END;

CREATE TABLE agent_turn_metrics (
    turn_id TEXT PRIMARY KEY REFERENCES agent_conversation_turns(id),
    input_tokens INTEGER CHECK(input_tokens IS NULL OR input_tokens>=0),
    output_tokens INTEGER CHECK(output_tokens IS NULL OR output_tokens>=0),
    cached_input_tokens INTEGER CHECK(cached_input_tokens IS NULL OR cached_input_tokens>=0),
    reasoning_tokens INTEGER CHECK(reasoning_tokens IS NULL OR reasoning_tokens>=0),
    total_tokens INTEGER CHECK(total_tokens IS NULL OR total_tokens>=0),
    observed_at TEXT NOT NULL
);

CREATE TABLE agent_fencing_counters (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id),
    generation INTEGER NOT NULL CHECK(generation>=0),
    updated_at TEXT NOT NULL
);
CREATE TABLE agent_execution_leases (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation>0),
    lease_token TEXT NOT NULL UNIQUE,
    operation_type TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    attempt_id TEXT,
    worker_id TEXT,
    provider_execution_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('RESERVED','ACTIVE','UNKNOWN','RELEASED')),
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT,
    release_reason TEXT,
    UNIQUE(agent_id,generation),
    UNIQUE(provider_execution_id),
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id)
);
CREATE UNIQUE INDEX one_unresolved_agent_lease ON agent_execution_leases(agent_id)
    WHERE status IN ('RESERVED','ACTIVE','UNKNOWN');
CREATE INDEX agent_leases_status ON agent_execution_leases(status,expires_at);

CREATE TABLE native_session_handles (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    native_reference TEXT NOT NULL,
    history_cursor INTEGER NOT NULL CHECK(history_cursor>=0),
    validity_digest TEXT NOT NULL,
    agent_revision INTEGER NOT NULL CHECK(agent_revision>0),
    compatibility_digest TEXT NOT NULL,
    availability TEXT NOT NULL CHECK(availability IN ('AVAILABLE','UNCHECKED','UNAVAILABLE','INVALID','AMBIGUOUS')),
    logical_status TEXT NOT NULL CHECK(logical_status IN ('CURRENT','STALE','INCOMPATIBLE','INVALID')),
    created_by_lease_id TEXT NOT NULL REFERENCES agent_execution_leases(id),
    created_generation INTEGER NOT NULL CHECK(created_generation>0),
    provenance_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    invalidated_at TEXT,
    invalidation_reason TEXT,
    UNIQUE(agent_id,worker_id,native_reference),
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id),
    FOREIGN KEY(agent_id,agent_revision) REFERENCES agent_definition_revisions(agent_id,revision)
);
CREATE INDEX native_handles_lookup ON native_session_handles(agent_id,worker_id,availability,logical_status,history_cursor);

CREATE TABLE context_reconstruction_manifests (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    lease_id TEXT NOT NULL REFERENCES agent_execution_leases(id),
    generation INTEGER NOT NULL CHECK(generation>0),
    operation_type TEXT NOT NULL,
    attempt_id TEXT,
    agent_revision INTEGER NOT NULL CHECK(agent_revision>0),
    history_cursor INTEGER NOT NULL CHECK(history_cursor>=0),
    algorithm_version INTEGER NOT NULL CHECK(algorithm_version>0),
    sources_json TEXT NOT NULL,
    git_references_json TEXT NOT NULL,
    instruction_digest TEXT NOT NULL,
    budget_json TEXT NOT NULL,
    estimated_tokens INTEGER NOT NULL CHECK(estimated_tokens>=0),
    included_json TEXT NOT NULL,
    excluded_json TEXT NOT NULL,
    completeness_json TEXT NOT NULL,
    context_digest TEXT NOT NULL,
    context_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(lease_id,generation),
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id),
    FOREIGN KEY(agent_id,agent_revision) REFERENCES agent_definition_revisions(agent_id,revision)
);
CREATE INDEX reconstruction_agent_cursor ON context_reconstruction_manifests(agent_id,history_cursor,created_at);

CREATE TABLE agent_continuity_decisions (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    lease_id TEXT NOT NULL REFERENCES agent_execution_leases(id),
    generation INTEGER NOT NULL CHECK(generation>0),
    worker_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('INITIAL','RESUME','RECONSTRUCT')),
    handle_id TEXT REFERENCES native_session_handles(id),
    manifest_id TEXT REFERENCES context_reconstruction_manifests(id),
    history_cursor INTEGER NOT NULL CHECK(history_cursor>=0),
    validity_digest TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(lease_id,generation),
    FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id)
);
CREATE INDEX continuity_agent ON agent_continuity_decisions(agent_id,created_at);
CREATE TABLE provider_sessions (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), agent_id TEXT NOT NULL, worker_id TEXT NOT NULL REFERENCES workers(id), workspace_id TEXT REFERENCES workspaces(id), purpose TEXT NOT NULL, context_hash TEXT NOT NULL, provider_reference TEXT, status TEXT NOT NULL, continuity_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(id,worker_id), FOREIGN KEY(agent_id,project_id) REFERENCES agents(id,project_id));
CREATE TABLE provider_executions (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, worker_id TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','RECONCILING','FINISHED')), outcome TEXT CHECK(outcome IN ('SUCCEEDED','FAILED','UNKNOWN','CANCELLED','WAITING_AUTH','WAITING_QUOTA','UNSUPPORTED')), provider_reference TEXT, error_category TEXT, result_json TEXT NOT NULL DEFAULT '{}', reconciliation_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, CHECK((state='FINISHED')=(outcome IS NOT NULL)), FOREIGN KEY(session_id,worker_id) REFERENCES provider_sessions(id,worker_id));
CREATE TABLE runtime_approval_requests (id TEXT PRIMARY KEY, worker_id TEXT NOT NULL REFERENCES workers(id), session_id TEXT NOT NULL REFERENCES provider_sessions(id), execution_id TEXT NOT NULL REFERENCES provider_executions(id), provider_request_ref TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('COMMAND','FILE_CHANGE','PERMISSIONS')), summary TEXT NOT NULL, details_json TEXT NOT NULL, allowed_decisions_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('PENDING','DECISION_RECORDED','DELIVERING','APPROVED','DENIED','EXPIRED','UNKNOWN')), decision TEXT CHECK(decision IN ('APPROVE','DENY')), actor TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT, delivered_at TEXT, resolved_at TEXT, diagnostic TEXT, UNIQUE(worker_id,execution_id,provider_request_ref));
CREATE INDEX runtime_approval_pending ON runtime_approval_requests(status,created_at);

CREATE TABLE issue_workflows (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), github_issue_id INTEGER NOT NULL, issue_number INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(project_id,github_issue_id), UNIQUE(project_id,issue_number));
CREATE TABLE authorized_messages (id TEXT PRIMARY KEY, issue_id TEXT REFERENCES issue_workflows(id), remote_kind TEXT NOT NULL, remote_id TEXT NOT NULL, author_github_id INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(remote_kind,remote_id));
CREATE TABLE external_message_revisions (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL REFERENCES authorized_messages(id),
    revision INTEGER NOT NULL CHECK(revision>0),
    body TEXT NOT NULL,
    body_digest TEXT NOT NULL,
    remote_updated_at TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(message_id,revision), UNIQUE(message_id,body_digest)
);
CREATE TRIGGER immutable_message_revision_update BEFORE UPDATE ON external_message_revisions BEGIN SELECT RAISE(ABORT,'message revisions are immutable'); END;
CREATE TRIGGER immutable_message_revision_delete BEFORE DELETE ON external_message_revisions BEGIN SELECT RAISE(ABORT,'message revisions are immutable'); END;
CREATE TABLE conversation_requests (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    issue_id TEXT NOT NULL REFERENCES issue_workflows(id),
    message_id TEXT NOT NULL REFERENCES authorized_messages(id),
    message_revision_id TEXT NOT NULL REFERENCES external_message_revisions(id),
    target_agent_id TEXT REFERENCES agents(id),
    parent_request_id TEXT REFERENCES conversation_requests(id),
    kind TEXT NOT NULL CHECK(kind IN ('INTERPRET','DELEGATED')),
    state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','DELEGATION_PENDING','RESPONSE_READY','PUBLICATION_PENDING','WAITING_RETRY','COMPLETED','FAILED','UNKNOWN','REJECTED')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count>=0),
    next_retry_at TEXT,
    error_category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(message_revision_id,kind,target_agent_id),
    FOREIGN KEY(target_agent_id,project_id) REFERENCES agents(id,project_id)
);
CREATE INDEX conversation_requests_ready ON conversation_requests(state,next_retry_at,created_at,id);
CREATE INDEX conversation_requests_issue ON conversation_requests(issue_id,created_at,id);
CREATE UNIQUE INDEX conversation_requests_one_interpretation
    ON conversation_requests(message_id) WHERE kind = 'INTERPRET';
CREATE TABLE conversation_interpretations (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE REFERENCES conversation_requests(id),
    main_agent_id TEXT NOT NULL REFERENCES agents(id),
    intent TEXT NOT NULL CHECK(intent IN ('ANSWER','DELEGATE','PLAN','REVISE_PLAN','CLARIFY')),
    payload_json TEXT NOT NULL,
    execution_id TEXT UNIQUE REFERENCES provider_executions(id),
    created_at TEXT NOT NULL
);
CREATE TRIGGER immutable_interpretation_update BEFORE UPDATE ON conversation_interpretations BEGIN SELECT RAISE(ABORT,'interpretations are immutable'); END;
CREATE TRIGGER immutable_interpretation_delete BEFORE DELETE ON conversation_interpretations BEGIN SELECT RAISE(ABORT,'interpretations are immutable'); END;
CREATE TABLE conversation_delegations (
    id TEXT PRIMARY KEY,
    interpretation_id TEXT NOT NULL UNIQUE REFERENCES conversation_interpretations(id),
    source_request_id TEXT NOT NULL REFERENCES conversation_requests(id),
    delegated_request_id TEXT NOT NULL UNIQUE REFERENCES conversation_requests(id),
    target_agent_id TEXT NOT NULL REFERENCES agents(id),
    question TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE conversation_responses (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE REFERENCES conversation_requests(id),
    agent_id TEXT NOT NULL REFERENCES agents(id),
    response_kind TEXT NOT NULL CHECK(response_kind IN ('ANSWER','CLARIFY','SPECIALIST')),
    body TEXT NOT NULL,
    body_digest TEXT NOT NULL,
    execution_id TEXT REFERENCES provider_executions(id),
    created_at TEXT NOT NULL
);
CREATE TRIGGER immutable_conversation_response_update BEFORE UPDATE ON conversation_responses BEGIN SELECT RAISE(ABORT,'conversation responses are immutable'); END;
CREATE TABLE conversation_publications (
    id TEXT PRIMARY KEY,
    response_id TEXT NOT NULL UNIQUE REFERENCES conversation_responses(id),
    external_operation_id TEXT NOT NULL UNIQUE REFERENCES external_operations(id),
    github_comment_id INTEGER UNIQUE,
    status TEXT NOT NULL CHECK(status IN ('INTENDED','SUCCEEDED','UNKNOWN','FAILED')),
    part_count INTEGER NOT NULL DEFAULT 1 CHECK(part_count>0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE plan_revision_supersessions (
    plan_revision_id TEXT PRIMARY KEY REFERENCES plan_revisions(id),
    request_id TEXT NOT NULL REFERENCES conversation_requests(id),
    replacement_plan_revision_id TEXT UNIQUE REFERENCES plan_revisions(id),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE discarded_events (id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), remote_kind TEXT NOT NULL, remote_id TEXT NOT NULL, author_github_id INTEGER, remote_created_at TEXT NOT NULL, discard_reason TEXT NOT NULL, UNIQUE(remote_kind,remote_id));
CREATE TABLE plan_revisions (id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issue_workflows(id), revision INTEGER NOT NULL CHECK(revision>0), status TEXT NOT NULL, canonical_hash TEXT NOT NULL, plan_json TEXT NOT NULL, contract_version INTEGER NOT NULL CHECK(contract_version=2), catalog_digest TEXT NOT NULL, catalog_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(issue_id,revision), UNIQUE(issue_id,canonical_hash));
CREATE TRIGGER immutable_plan_update BEFORE UPDATE ON plan_revisions BEGIN SELECT RAISE(ABORT,'plan revisions are immutable'); END;
CREATE TRIGGER immutable_plan_delete BEFORE DELETE ON plan_revisions BEGIN SELECT RAISE(ABORT,'plan revisions are immutable'); END;
CREATE TABLE approvals (id TEXT PRIMARY KEY, plan_revision_id TEXT NOT NULL UNIQUE REFERENCES plan_revisions(id), plan_hash TEXT NOT NULL, approver_github_id INTEGER NOT NULL, remote_event_id TEXT NOT NULL UNIQUE, approved_at TEXT NOT NULL);
CREATE TRIGGER approval_hash_matches BEFORE INSERT ON approvals WHEN NEW.plan_hash<>(SELECT canonical_hash FROM plan_revisions WHERE id=NEW.plan_revision_id) BEGIN SELECT RAISE(ABORT,'approval hash does not match plan revision'); END;
CREATE TABLE plan_agent_operations (id TEXT PRIMARY KEY, plan_revision_id TEXT NOT NULL REFERENCES plan_revisions(id), ordinal INTEGER NOT NULL CHECK(ordinal>=0), operation TEXT NOT NULL CHECK(operation IN ('create','update','archive','reactivate')), identifier TEXT NOT NULL, expected_revision INTEGER, payload_json TEXT NOT NULL, justification TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('PROPOSED','APPLIED')), result_agent_id TEXT REFERENCES agents(id), result_revision INTEGER, UNIQUE(plan_revision_id,ordinal), UNIQUE(plan_revision_id,identifier));
CREATE TABLE plan_materializations (id TEXT PRIMARY KEY, plan_revision_id TEXT NOT NULL UNIQUE REFERENCES plan_revisions(id), approval_id TEXT NOT NULL UNIQUE REFERENCES approvals(id), status TEXT NOT NULL CHECK(status IN ('PENDING','SUCCEEDED','CONFLICT','FAILED')), operation_count INTEGER NOT NULL DEFAULT 0, task_count INTEGER NOT NULL DEFAULT 0, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE issue_task_counters (issue_id TEXT PRIMARY KEY REFERENCES issue_workflows(id), last_number INTEGER NOT NULL CHECK(last_number>=0), updated_at TEXT NOT NULL);
CREATE TABLE tasks (id TEXT PRIMARY KEY, plan_revision_id TEXT NOT NULL REFERENCES plan_revisions(id), issue_id TEXT NOT NULL REFERENCES issue_workflows(id), logical_id TEXT NOT NULL, visible_number INTEGER NOT NULL CHECK(visible_number>0), visible_ref TEXT NOT NULL, title TEXT NOT NULL, canonical_branch TEXT NOT NULL, canonical_pr_title TEXT NOT NULL, agent_id TEXT NOT NULL REFERENCES agents(id), agent_revision INTEGER NOT NULL CHECK(agent_revision>0), description TEXT NOT NULL, acceptance_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(plan_revision_id,logical_id), UNIQUE(issue_id,visible_number), UNIQUE(issue_id,visible_ref), UNIQUE(issue_id,canonical_branch), FOREIGN KEY(agent_id,agent_revision) REFERENCES agent_definition_revisions(agent_id,revision));
CREATE TRIGGER task_issue_matches_plan BEFORE INSERT ON tasks WHEN NEW.issue_id<>(SELECT issue_id FROM plan_revisions WHERE id=NEW.plan_revision_id) BEGIN SELECT RAISE(ABORT,'task issue does not match plan'); END;
CREATE TRIGGER task_number_was_allocated BEFORE INSERT ON tasks WHEN NOT EXISTS(SELECT 1 FROM issue_task_counters c WHERE c.issue_id=NEW.issue_id AND c.last_number>=NEW.visible_number) BEGIN SELECT RAISE(ABORT,'task number was not allocated'); END;
CREATE TRIGGER immutable_task_public_identity BEFORE UPDATE OF issue_id,visible_number,visible_ref,canonical_branch,canonical_pr_title ON tasks WHEN OLD.issue_id<>NEW.issue_id OR OLD.visible_number<>NEW.visible_number OR OLD.visible_ref<>NEW.visible_ref OR OLD.canonical_branch<>NEW.canonical_branch OR OLD.canonical_pr_title<>NEW.canonical_pr_title BEGIN SELECT RAISE(ABORT,'task public identity is immutable'); END;
CREATE INDEX tasks_agent_state ON tasks(agent_id,status);
CREATE TABLE task_dependencies (task_id TEXT NOT NULL REFERENCES tasks(id), depends_on_task_id TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY(task_id,depends_on_task_id), CHECK(task_id<>depends_on_task_id));
CREATE TABLE pull_requests (id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id), github_pr_id INTEGER NOT NULL, number INTEGER NOT NULL, head_ref TEXT NOT NULL, base_ref TEXT NOT NULL, head_sha TEXT NOT NULL, status TEXT NOT NULL, merge_commit_sha TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE review_events (id TEXT PRIMARY KEY, pull_request_id TEXT NOT NULL REFERENCES pull_requests(id), remote_kind TEXT NOT NULL, remote_id TEXT NOT NULL, author_github_id INTEGER NOT NULL, body TEXT NOT NULL, state TEXT, created_at TEXT NOT NULL, UNIQUE(remote_kind,remote_id));
CREATE TABLE corrections (id TEXT PRIMARY KEY, pull_request_id TEXT NOT NULL REFERENCES pull_requests(id), source_review_id TEXT NOT NULL REFERENCES review_events(id), scope TEXT NOT NULL, status TEXT NOT NULL, previous_sha TEXT NOT NULL, new_sha TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(source_review_id));
CREATE TABLE verified_merges (id TEXT PRIMARY KEY, pull_request_id TEXT NOT NULL UNIQUE REFERENCES pull_requests(id), merge_commit_sha TEXT NOT NULL, method TEXT, verified_at TEXT NOT NULL);
CREATE TABLE workflow_publications (id TEXT PRIMARY KEY, plan_revision_id TEXT NOT NULL UNIQUE REFERENCES plan_revisions(id), external_operation_id TEXT NOT NULL UNIQUE, github_comment_id INTEGER, status TEXT NOT NULL CHECK(status IN ('INTENDED','SUCCEEDED','UNKNOWN','FAILED')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE task_runs (id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), workspace_id TEXT REFERENCES workspaces(id), session_id TEXT REFERENCES provider_sessions(id), execution_id TEXT REFERENCES provider_executions(id), branch_name TEXT NOT NULL, base_sha TEXT NOT NULL, result_sha TEXT, status TEXT NOT NULL CHECK(status IN ('PREPARING','RUNNING','SUCCEEDED','FAILED','UNKNOWN')), created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(task_id));
CREATE TABLE workflow_cursors (project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE, last_poll_at TEXT, last_success_at TEXT, last_error TEXT, updated_at TEXT NOT NULL);

CREATE TABLE external_operations (id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_type TEXT NOT NULL, source_id TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE, payload_hash TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('INTENDED','RUNNING','SUCCEEDED','FAILED','UNKNOWN','CANCELLED')), remote_reference TEXT, reconciliation_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE scheduled_jobs (id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id), kind TEXT NOT NULL, source_type TEXT NOT NULL, source_id TEXT NOT NULL, state TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0, eligible_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, operation_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX scheduled_jobs_ready ON scheduled_jobs(state,eligible_at,priority);
CREATE TABLE job_leases (job_id TEXT PRIMARY KEY REFERENCES scheduled_jobs(id), runner_id TEXT NOT NULL, lease_token TEXT NOT NULL UNIQUE, acquired_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE operational_pauses (id TEXT PRIMARY KEY, scope_type TEXT NOT NULL, scope_id TEXT, kind TEXT NOT NULL, reason TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL, released_at TEXT);
CREATE TABLE recovery_barriers (id TEXT PRIMARY KEY, reason TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, cleared_at TEXT, cleared_by TEXT);
CREATE TABLE maintenance_journals (id TEXT PRIMARY KEY, operation_type TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE issue_activation_periods (
    id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issue_workflows(id), generation INTEGER NOT NULL CHECK(generation>0),
    activated_event_id TEXT NOT NULL UNIQUE, activated_by INTEGER NOT NULL, activated_at TEXT NOT NULL,
    deactivated_event_id TEXT UNIQUE, deactivated_by INTEGER, deactivated_at TEXT,
    UNIQUE(issue_id,generation), CHECK((deactivated_at IS NULL)=(deactivated_event_id IS NULL))
);
CREATE UNIQUE INDEX one_active_period_per_issue ON issue_activation_periods(issue_id) WHERE deactivated_at IS NULL;
CREATE TABLE conversation_message_classifications (
    message_id TEXT PRIMARY KEY REFERENCES authorized_messages(id), activation_generation INTEGER,
    classification TEXT NOT NULL CHECK(classification IN ('ACTIVE_REQUEST','INITIAL_CONTEXT','INACTIVE_CONTEXT','INVALIDATED')),
    classified_at TEXT NOT NULL
);
CREATE TABLE github_label_events (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), issue_id TEXT NOT NULL REFERENCES issue_workflows(id),
    remote_event_id TEXT NOT NULL UNIQUE, event_kind TEXT NOT NULL CHECK(event_kind IN ('labeled','unlabeled')),
    label_name TEXT NOT NULL, actor_github_id INTEGER NOT NULL, remote_created_at TEXT NOT NULL,
    observed_at TEXT NOT NULL, processing_state TEXT NOT NULL CHECK(processing_state IN ('PENDING','PROCESSED','REJECTED','HELD','AMBIGUOUS')),
    result TEXT, target_plan_revision_id TEXT REFERENCES plan_revisions(id), activation_generation INTEGER,
    FOREIGN KEY(issue_id,activation_generation) REFERENCES issue_activation_periods(issue_id,generation)
);
CREATE INDEX github_label_events_pending ON github_label_events(processing_state,remote_created_at,remote_event_id);
CREATE TABLE plan_cycles (
    id TEXT PRIMARY KEY, issue_id TEXT NOT NULL REFERENCES issue_workflows(id), sequence INTEGER NOT NULL CHECK(sequence>0),
    state TEXT NOT NULL CHECK(state IN ('PROPOSED','MATERIALIZED','CANCELLING','CANCELLED','COMPLETED','FAILED')),
    created_request_id TEXT REFERENCES conversation_requests(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(issue_id,sequence)
);
CREATE UNIQUE INDEX one_operational_plan_per_issue ON plan_cycles(issue_id) WHERE state IN ('PROPOSED','MATERIALIZED','CANCELLING');
CREATE TABLE plan_revision_cycles (
    plan_revision_id TEXT PRIMARY KEY REFERENCES plan_revisions(id), plan_id TEXT NOT NULL REFERENCES plan_cycles(id),
    cycle_revision INTEGER NOT NULL CHECK(cycle_revision>0), eligibility TEXT NOT NULL CHECK(eligibility IN ('ELIGIBLE','SUPERSEDED','CANCELLED')),
    UNIQUE(plan_id,cycle_revision)
);
CREATE TABLE plan_label_actions (
    id TEXT PRIMARY KEY, label_event_id TEXT NOT NULL UNIQUE REFERENCES github_label_events(id),
    action TEXT NOT NULL CHECK(action IN ('APPROVE','CANCEL')), plan_id TEXT REFERENCES plan_cycles(id),
    plan_revision_id TEXT REFERENCES plan_revisions(id), plan_digest TEXT, activation_generation INTEGER,
    state TEXT NOT NULL CHECK(state IN ('PENDING','HELD','APPLIED','REJECTED','AMBIGUOUS')),
    reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX plan_label_actions_state ON plan_label_actions(state,created_at,id);
CREATE TABLE issue_label_projection (
    issue_id TEXT PRIMARY KEY REFERENCES issue_workflows(id), desired_json TEXT NOT NULL DEFAULT '[]',
    observed_json TEXT NOT NULL DEFAULT '[]', aggregate_state TEXT, last_error TEXT, updated_at TEXT NOT NULL
);
