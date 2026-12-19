# AGENTS.md — vibecoder 0.0.2 development

The active architecture is the provider-neutral M07 line. M06 documents the
validated 0.0.1 baseline. Do not add compatibility mechanisms for retired
0.4.0 or superseded 0.0.1 persistence and identity models.

## Invariants

- Provider-specific concepts stay behind plugin ports.
- The core never exposes the GitHub credential to an AI plugin.
- `UNKNOWN` executions and external operations require reconciliation; never retry blindly.
- Permanent agent identifiers are immutable and scoped by project. Agent
  identity/history belong to vibecoder, never to a worker or provider session.
- Secrets are references in SQLite, never values.
- Unauthorised remote text must not enter agent-visible persistence.
- Preserve workspace confinement, immutable revisions, human approvals, and verified merges.

## Development

- Use `apply_patch` for edits and preserve unrelated working-tree changes.
- Tests are offline by default; live tests require explicit opt-in.
- Keep the dedicated development VM and user dogfooding servers strictly
  separate.  The development VM may be used autonomously for project work;
  every access to a user's work server, including read-only diagnostics,
  requires fresh, action-specific authorization.  Never version work-server
  addresses, credentials or private evidence.
- Reproduce dogfooding incidents with synthetic databases, fixtures and the
  development VM whenever possible.  Do not treat a prior intervention on a
  work server as continuing authorization.
- Do not add compatibility adapters for the 0.4.0 line.
- M06.4 adds read-only local Git discovery and daemon-owned project registration.
  The user's checkout is never an operational workspace or source of files.
- M06.5 adds trusted declarative plugins, workers and a private runtime protocol.
  DirectProcessLauncher is test-only and never a claimed security boundary.
- M06.6 keeps the Codex client inside its isolated plugin runtime. Only a
  confirmed `turn/completed` with `status=completed` is success; do not claim
  cancellation or reconciliation until that Codex version is live-validated.
- M06.6.2 runtime approvals are per provider action, deny by default, and
  distinct from plan approvals. Never replay an unconfirmed approval after a
  restart; preserve it as `UNKNOWN`.
- M06.7 permits automatic materialization of logical agents only from a
  validated, human-approved immutable plan. Provider workers never own the
  administrative records or GitHub effects.
- M06.11 separates plan approval from worker action policy. `autonomous`
  means Codex `never` approval inside `workspace-write`, never unrestricted;
  residual approval requests are denied and cannot be auto-accepted.
- M06.13 gives every plan/task provider attempt a new immutable identity.
  Confirmed quota failures may wait and retry; functional failures require an
  explicit retry; ambiguous effects remain `UNKNOWN`. Independent tasks verify
  current remote HEAD while dependent tasks inherit predecessor results.
- M07.1 makes schema v2 `agents`, immutable definition revisions and lifecycle
  events authoritative. Every registered project has exactly one active
  `main`; specialist removal means archival, never identifier reuse or deletion.
- M07.3 makes schema v4 agent leases and fencing authoritative for execution.
  Worker selection is session-blind; native handles are worker-local optional
  optimizations and stale cursors require deterministic context reconstruction.
- M07.4 makes schema v5 approved multi-agent plans authoritative for agent
  lifecycle and task assignment. `main` alone plans; exact human approval is
  revalidated and materialized atomically. Git knowledge requires human merge.
- M07.5 makes schema v6 GitHub Issue conversations persistent and natural.
  Main interprets a strict intent contract; specialists answer only through
  durable delegation. Conversation execution is forced read-only and never
  approves, cancels, writes project files or bypasses agent leases.
- M07.6 makes schema v7 label events authoritative for Issue activation and
  explicit plan actions. Snapshots never authorize; approve/cancel bind to one
  published revision, and cancellation never discards prior results or UNKNOWN.
  A remotely closed Issue auto-deactivates only after its latest plan is truly
  completed; premature closure never stops approved work.
- M07.7 makes schema v8 worker retirements authoritative. DRAINING workers
  receive no new work; RETIRED rows and handles remain historical evidence.
  Never bypass UNKNOWN or delete Unix resources whose ownership is uncertain.
- M07.8 makes schema v9 Issue-scoped cumulative task numbers authoritative.
  Public task IDs, canonical branches and PR titles are immutable materialized
  results; proposals, retries, corrections and administrative plans consume no numbers.
- M08.1 makes schema v10 controlled UNKNOWN recovery authoritative. Prefer
  evidence-based reconciliation; exceptional administrative resolutions retain
  uncertainty, require future-safety checks and never declare arbitrary success.
- M08.2 makes schema v11 capacity waits and worker reservations authoritative.
  Pure capacity waiting creates no effective attempt. Reserve worker capacity
  and agent exclusion transactionally before creating execution history; a
  post-reservation race remains a recorded pre-provider attempt.
- M08.3 makes schema v12 bounded plan correction authoritative. Agent
  identifiers use the shared domain grammar; invalid proposals are never
  published, receive at most one durable full-plan correction, and never
  consume approval or task-number identities. `NO_CHANGES` remains a
  functional task failure in 0.0.2.
- M08.4 separates canonical JSON, transport JSON and Markdown presentation.
  Never change digests or a persisted external payload merely to improve
  rendering; reconcile UNKNOWN publications by their original evidence.
- M08.5 makes schema v13 incidents and notification outbox authoritative.
  Notifications are deterministic daemon effects, never inference; immutable
  payloads use the external ledger and ambiguous delivery is never retried blindly.
- M09.2 makes schema v15 execution phase evidence, durable runtime handoffs and
  workspace restorations authoritative. A known runtime result never erases a
  later restore failure, but cannot complete a task without restore, fencing,
  contract, Git and ledger checks; conflicting handoff content is a barrier.
- The CLI must never open SQLite. Mutations belong to the daemon and use kernel peer credentials.
- The GitHub PAT is daemon-owned secret material. Never include it in domain
  objects, diagnostics, audit details, exceptions, URLs, arguments or plugin contracts.

