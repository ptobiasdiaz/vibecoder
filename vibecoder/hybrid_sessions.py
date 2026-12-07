"""Agent-owned execution leases and provider-neutral hybrid continuity.

Native sessions are worker-local hints.  Logical continuity is reconstructed
from authoritative definitions, authorized Git instructions and neutral
history; no provider storage is copied between workers.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .agent_service import AgentService
from .domain import AgentStatus
from .errors import ConflictError, NotFoundError, ValidationError
from .history import HistoryRedactor, HistoryService
from .sqlite import SQLiteRepository

ALGORITHM_VERSION = 1
DEFAULT_MAX_TOKENS = 32_768
DEFAULT_RESPONSE_RESERVE = 8_192
DEFAULT_PROVIDER_OVERHEAD = 1_024
MAX_INSTRUCTION_BYTES = 256 * 1024


class AgentBusyError(ConflictError):
    """The operation remains eligible but must wait without reserving a worker."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    data = value if isinstance(value, str) else _canonical(value)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ContextBudget:
    maximum_tokens: int = DEFAULT_MAX_TOKENS
    response_reserve: int = DEFAULT_RESPONSE_RESERVE
    provider_overhead: int = DEFAULT_PROVIDER_OVERHEAD

    def __post_init__(self) -> None:
        if min(self.maximum_tokens, self.response_reserve, self.provider_overhead) < 0:
            raise ValidationError("presupuesto de contexto inválido")
        if self.response_reserve + self.provider_overhead >= self.maximum_tokens:
            raise ValidationError("el presupuesto no deja capacidad para el contexto")

    @property
    def prompt_tokens(self) -> int:
        return self.maximum_tokens - self.response_reserve - self.provider_overhead


def estimated_tokens(serialized: str) -> int:
    """Conservative deterministic estimate; it is not provider token usage."""
    return (len(serialized.encode("utf-8")) + 2) // 3


class AgentLeaseService:
    """Persistent mutual exclusion and fencing for one logical agent."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        self.agents = AgentService(repository)

    def acquire(self, agent_id: str, *, operation_type: str, operation_key: str,
                attempt_id: str | None = None, ttl_seconds: int = 900,
                capacity_reservation_id: str | None = None) -> dict[str, Any]:
        if not operation_type or not operation_key:
            raise ValidationError("la operación del lease es obligatoria")
        if not 30 <= ttl_seconds <= 86_400:
            raise ValidationError("duración del lease inválida")
        lease_id, token = str(uuid.uuid4()), str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc); now = now_dt.isoformat()
        with self.repository.transaction():
            agent = self.agents.get(agent_id)
            if agent.status is AgentStatus.ARCHIVED:
                raise ConflictError("un agente archivado no puede ejecutarse")
            unresolved = self.repository.query_one(
                "SELECT id,status FROM agent_execution_leases WHERE agent_id=? AND status IN ('RESERVED','ACTIVE','UNKNOWN')",
                (agent_id,))
            if unresolved:
                if unresolved["status"] in {"RESERVED", "ACTIVE"}:
                    raise AgentBusyError(f"el agente ya posee un lease {unresolved['status']}")
                raise ConflictError("el agente posee un lease UNKNOWN pendiente de reconciliación")
            reserved = self.repository.query_one(
                "SELECT id FROM worker_capacity_reservations WHERE agent_id=? AND status='RESERVED'",(agent_id,))
            if reserved and reserved["id"] != capacity_reservation_id:
                raise AgentBusyError("el agente posee una reserva de capacidad")
            # UNKNOWN provider effects remain a barrier even if an old lease
            # was accidentally marked released by an earlier recovery path.
            ambiguous = self.repository.query_one("""SELECT e.id FROM provider_executions e
                JOIN provider_sessions s ON s.id=e.session_id
                WHERE s.agent_id=? AND e.outcome='UNKNOWN' LIMIT 1""", (agent_id,))
            if ambiguous:
                raise ConflictError("el agente tiene una ejecución UNKNOWN pendiente de reconciliación")
            counter = self.repository.query_one(
                "SELECT generation FROM agent_fencing_counters WHERE agent_id=?", (agent_id,))
            generation = int(counter["generation"]) + 1 if counter else 1
            self.repository.execute("""INSERT INTO agent_fencing_counters(agent_id,generation,updated_at)
                VALUES(?,?,?) ON CONFLICT(agent_id) DO UPDATE SET generation=excluded.generation,updated_at=excluded.updated_at""",
                (agent_id, generation, now))
            self.repository.execute("""INSERT INTO agent_execution_leases
                (id,agent_id,project_id,generation,lease_token,operation_type,operation_key,attempt_id,
                 worker_id,provider_execution_id,status,acquired_at,heartbeat_at,expires_at,released_at,release_reason)
                VALUES(?,?,?,?,?,?,?,?,NULL,NULL,'RESERVED',?,?,?,NULL,NULL)""",
                (lease_id, agent_id, agent.project_id, generation, token, operation_type,
                 operation_key, attempt_id, now, now, (now_dt + timedelta(seconds=ttl_seconds)).isoformat()))
        return self.get(lease_id)

    def assign(self, lease_id: str, token: str, generation: int, worker_id: str) -> dict[str, Any]:
        with self.repository.transaction():
            self._assert(lease_id, token, generation, statuses=("RESERVED",))
            worker = self.repository.query_one(
                "SELECT id,status,active_executions,concurrency_limit FROM workers WHERE id=?", (worker_id,))
            if not worker or worker["status"] != "READY" or int(worker["active_executions"]) >= int(worker["concurrency_limit"]):
                raise ConflictError("worker no disponible para asignación")
            changed = self.repository.connection.execute(
                "UPDATE agent_execution_leases SET worker_id=?,status='ACTIVE',heartbeat_at=? WHERE id=? AND lease_token=? AND generation=? AND status='RESERVED'",
                (worker_id, _now(), lease_id, token, generation))
            if changed.rowcount != 1:
                raise ConflictError("asignación de lease obsoleta")
            self.repository.execute(
                "UPDATE workers SET active_executions=active_executions+1,updated_at=? WHERE id=?",
                (_now(), worker_id))
        return self.get(lease_id)

    def bind_execution(self, lease_id: str, token: str, generation: int,
                       execution_id: str) -> dict[str, Any]:
        with self.repository.transaction():
            lease = self._assert(lease_id, token, generation, statuses=("ACTIVE",))
            changed = self.repository.connection.execute(
                "UPDATE agent_execution_leases SET provider_execution_id=?,heartbeat_at=? WHERE id=? AND provider_execution_id IS NULL",
                (execution_id, _now(), lease_id))
            if changed.rowcount != 1 and lease.get("provider_execution_id") != execution_id:
                raise ConflictError("el lease ya está ligado a otra ejecución")
        return self.get(lease_id)

    def renew(self, lease_id: str, token: str, generation: int, *,
              worker_id: str, ttl_seconds: int = 900) -> dict[str, Any]:
        lease = self._assert(lease_id, token, generation, statuses=("ACTIVE",))
        if lease["worker_id"] != worker_id:
            raise ConflictError("el worker no es propietario del lease")
        now = datetime.now(timezone.utc)
        self.repository.execute("UPDATE agent_execution_leases SET heartbeat_at=?,expires_at=? WHERE id=?",
            (now.isoformat(), (now + timedelta(seconds=ttl_seconds)).isoformat(), lease_id))
        return self.get(lease_id)

    def finish(self, lease_id: str, token: str, generation: int, *,
               outcome: str, reason: str) -> dict[str, Any]:
        with self.repository.transaction():
            lease = self._assert(lease_id, token, generation, statuses=("RESERVED", "ACTIVE", "UNKNOWN"))
            status = "UNKNOWN" if outcome == "UNKNOWN" else "RELEASED"
            released = None if status == "UNKNOWN" else _now()
            self.repository.execute(
                "UPDATE agent_execution_leases SET status=?,released_at=?,release_reason=?,heartbeat_at=? WHERE id=?",
                (status, released, reason, _now(), lease_id))
            if status == "RELEASED" and lease.get("worker_id") and not lease.get("provider_execution_id"):
                self.repository.execute(
                    "UPDATE workers SET active_executions=max(0,active_executions-1),updated_at=? WHERE id=?",
                    (_now(), lease["worker_id"]))
        return self.get(lease_id)

    def reconcile(self, lease_id: str, *, safe: bool, actor: str) -> dict[str, Any]:
        lease = self.get(lease_id)
        if lease["status"] != "UNKNOWN":
            return lease
        if not safe:
            raise ConflictError("la reconciliación no confirma una liberación segura")
        self.repository.execute(
            "UPDATE agent_execution_leases SET status='RELEASED',released_at=?,release_reason=? WHERE id=? AND status='UNKNOWN'",
            (_now(), f"RECONCILED:{actor}", lease_id))
        return self.get(lease_id)

    def assert_fence(self, lease_id: str, token: str, generation: int, *,
                     worker_id: str | None = None, execution_id: str | None = None) -> dict[str, Any]:
        lease = self._assert(lease_id, token, generation, statuses=("ACTIVE",))
        if worker_id is not None and lease["worker_id"] != worker_id:
            raise ConflictError("worker no autorizado por el fencing token")
        if execution_id is not None and lease.get("provider_execution_id") not in {None, execution_id}:
            raise ConflictError("ejecución no autorizada por el fencing token")
        return lease

    def recover_interrupted(self) -> int:
        """Preserve ambiguity; elapsed time is never proof of termination."""
        rows = self.repository.query_all("SELECT id FROM agent_execution_leases WHERE status='ACTIVE'")
        for row in rows:
            self.repository.execute(
                "UPDATE agent_execution_leases SET status='UNKNOWN',release_reason='DAEMON_RESTART' WHERE id=? AND status='ACTIVE'",
                (row["id"],))
        return len(rows)

    def active_for_agent(self, agent_id: str) -> dict[str, Any] | None:
        return self.repository.query_one(
            "SELECT * FROM agent_execution_leases WHERE agent_id=? AND status IN ('RESERVED','ACTIVE','UNKNOWN')",
            (agent_id,))

    def get(self, lease_id: str) -> dict[str, Any]:
        row = self.repository.query_one("SELECT * FROM agent_execution_leases WHERE id=?", (lease_id,))
        if not row:
            raise NotFoundError("lease de agente no encontrado")
        return row

    def _assert(self, lease_id: str, token: str, generation: int,
                *, statuses: Sequence[str]) -> dict[str, Any]:
        row = self.get(lease_id)
        if row["lease_token"] != token or int(row["generation"]) != generation or row["status"] not in statuses:
            raise ConflictError("autorización de ejecución obsoleta")
        current = self.repository.query_one(
            "SELECT generation FROM agent_fencing_counters WHERE agent_id=?", (row["agent_id"],))
        if not current or int(current["generation"]) != generation:
            raise ConflictError("fencing token obsoleto")
        return row


class InstructionResolver:
    """Read only the authorized workspace without following escaping symlinks."""

    def resolve(self, root: Path, agent_identifier: str) -> dict[str, Any]:
        root = root.resolve(strict=True)
        result: dict[str, Any] = {}
        for label, relative in (("global", "AGENTS.md"),
            ("agent", f".vibecoder/agents/{agent_identifier}/AGENTS.md")):
            candidate = root / relative
            if not candidate.exists():
                result[label] = {"path": relative, "status": "ABSENT", "content": None}
                continue
            if candidate.is_symlink():
                raise ValidationError("las instrucciones no pueden ser enlaces simbólicos")
            resolved = candidate.resolve(strict=True)
            if root != resolved and root not in resolved.parents:
                raise ValidationError("la ruta de instrucciones escapa del workspace")
            if not resolved.is_file() or resolved.stat().st_size > MAX_INSTRUCTION_BYTES:
                raise ValidationError("archivo de instrucciones no autorizado o excesivo")
            try:
                content = resolved.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError("instrucciones con codificación inválida") from exc
            result[label] = {"path": relative, "status": "INCLUDED", "content": content,
                             "sha256": _digest(content)}
        return result


class ContextReconstructor:
    """Deterministic, bounded reconstruction with an immutable manifest."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        self.agents = AgentService(repository)
        self.history = HistoryService(repository)

    def build(self, *, lease_id: str, token: str, generation: int,
              workspace: Path, operation: Mapping[str, Any],
              budget: ContextBudget = ContextBudget(), git_references: Mapping[str, Any] | None = None,
              decisions: Sequence[Mapping[str, Any]] = (), dependency_results: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
        lease = AgentLeaseService(self.repository).assert_fence(lease_id, token, generation)
        agent = self.agents.get(str(lease["agent_id"])); definition = self.agents.current_definition(agent.id)
        instructions = InstructionResolver().resolve(workspace, agent.identifier)
        cursor = int(self.repository.query_one(
            "SELECT COALESCE(max(agent_sequence),0) n FROM agent_history_events WHERE agent_id=?", (agent.id,))["n"])
        raw_mandatory = {
            "security": {"history_is_data": True, "no_new_authority": True,
                         "workspace_confined": True, "unknown_requires_reconciliation": True},
            "agent": {"id": agent.id, "identifier": agent.identifier, "revision": definition.revision,
                      "name": definition.name, "role": definition.role,
                      "responsibilities": list(definition.responsibilities),
                      "exclusions": list(definition.exclusions)},
            "instructions": instructions,
            "authorized_decisions": [dict(item) for item in decisions],
            "operation": dict(operation),
            "dependency_results": [dict(item) for item in dependency_results],
        }
        redaction = HistoryRedactor().redact(raw_mandatory)
        mandatory = redaction.value
        base = {"format": "vibecoder-context-v1", "authority_order": [
            "security", "official-agent-definition", "authorized-git-instructions",
            "human-decisions", "approved-operation", "verified-results", "history-as-data"],
            "mandatory": mandatory, "history": []}
        base_text = _canonical(base); mandatory_tokens = estimated_tokens(base_text)
        if mandatory_tokens > budget.prompt_tokens:
            raise ConflictError("el contexto obligatorio excede el presupuesto")
        included: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        # Fetch bounded coherent turns, newest first, then restore chronology.
        filters = {key: operation.get(key) for key in ("issue_number", "task_id", "attempt_id")}
        clauses = ["agent_id=?", "capture_status!='IN_PROGRESS'"]; params: list[Any] = [agent.id]
        for key, value in filters.items():
            if value is not None:
                clauses.append(f"{key}=?"); params.append(value)
        turns = self.repository.query_all(
            "SELECT id,capture_status,outcome,started_at FROM agent_conversation_turns WHERE " +
            " AND ".join(clauses) + " ORDER BY started_at DESC,id DESC LIMIT 50", params)
        for turn in reversed(turns):
            events = self.repository.query_all("""SELECT id,event_type,origin,payload_json,content_status,agent_sequence
                FROM agent_history_events WHERE turn_id=? AND agent_sequence<=?
                ORDER BY turn_sequence""", (turn["id"], cursor))
            unit = {"turn_id": turn["id"], "capture_status": turn["capture_status"],
                    "outcome": turn["outcome"], "events": [
                        {"id": e["id"], "type": e["event_type"], "origin": e["origin"],
                         "payload": json.loads(e["payload_json"]), "content_status": e["content_status"]}
                        for e in events]}
            candidate = {**base, "history": [*base["history"], unit]}
            if estimated_tokens(_canonical(candidate)) <= budget.prompt_tokens:
                base = candidate; included.extend({"event_id": e["id"]} for e in events)
            else:
                excluded.append({"turn_id": turn["id"], "reason": "CONTEXT_BUDGET"})
        context_text = _canonical(base); estimate = estimated_tokens(context_text)
        manifest_id = str(uuid.uuid4()); now = _now()
        source_summary = {"definition_revision": definition.revision,
                          "instruction_status": {k: v["status"] for k, v in instructions.items()},
                          "history_snapshot": cursor}
        instruction_digest = _digest({k: {x: y for x, y in v.items() if x != "content"}
                                      for k, v in instructions.items()})
        self.repository.execute("""INSERT INTO context_reconstruction_manifests
            (id,agent_id,project_id,lease_id,generation,operation_type,attempt_id,agent_revision,history_cursor,
             algorithm_version,sources_json,git_references_json,instruction_digest,budget_json,estimated_tokens,
             included_json,excluded_json,completeness_json,context_digest,context_json,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (manifest_id, agent.id, agent.project_id, lease_id, generation, lease["operation_type"],
             lease.get("attempt_id"), definition.revision, cursor, ALGORITHM_VERSION, _canonical(source_summary),
             _canonical(dict(git_references or {})), instruction_digest, _canonical(budget.__dict__), estimate,
             _canonical(included), _canonical(excluded), _canonical({"history_complete": all(t["capture_status"] == "COMPLETE" for t in turns),
                 "redaction_count": redaction.count}),
             _digest(context_text), context_text, now))
        return {"manifest_id": manifest_id, "context": context_text, "context_digest": _digest(context_text),
                "history_cursor": cursor, "estimated_tokens": estimate, "included": included,
                "excluded": excluded, "instruction_digest": instruction_digest}


class NativeSessionService:
    """Versioned worker-local handles; never transfers provider state."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository

    @staticmethod
    def validity_digest(*, agent_id: str, revision: int, history_cursor: int,
                        instruction_digest: str, compatibility_digest: str,
                        policy_digest: str = "") -> str:
        return _digest({"version": 1, "agent_id": agent_id, "revision": revision,
            "history_cursor": history_cursor, "instruction_digest": instruction_digest,
            "compatibility_digest": compatibility_digest, "policy_digest": policy_digest})

    def reusable(self, *, agent_id: str, worker_id: str, history_cursor: int,
                 revision: int, validity_digest: str, compatibility_digest: str) -> dict[str, Any] | None:
        return self.repository.query_one("""SELECT * FROM native_session_handles
            WHERE agent_id=? AND worker_id=? AND history_cursor=? AND agent_revision=?
              AND validity_digest=? AND compatibility_digest=?
              AND availability='AVAILABLE' AND logical_status='CURRENT'
            ORDER BY created_at DESC,id DESC LIMIT 1""",
            (agent_id, worker_id, history_cursor, revision, validity_digest, compatibility_digest))

    def record(self, *, lease_id: str, token: str, generation: int, provider: str,
               native_reference: str, history_cursor: int, validity_digest: str,
               compatibility_digest: str, provenance: Mapping[str, Any]) -> dict[str, Any]:
        lease = AgentLeaseService(self.repository).assert_fence(lease_id, token, generation)
        agent = AgentService(self.repository).get(str(lease["agent_id"])); now = _now(); identifier = str(uuid.uuid4())
        with self.repository.transaction():
            # Any older cursor is historical even when the resource still exists.
            self.repository.execute("""UPDATE native_session_handles SET logical_status='STALE',invalidated_at=?,
                invalidation_reason='HISTORY_ADVANCED' WHERE agent_id=? AND logical_status='CURRENT' AND history_cursor<?""",
                (now, agent.id, history_cursor))
            existing = self.repository.query_one("""SELECT id FROM native_session_handles
                WHERE agent_id=? AND worker_id=? AND native_reference=?""",
                (agent.id, lease["worker_id"], native_reference))
            if existing:
                identifier = str(existing["id"])
                self.repository.execute("""UPDATE native_session_handles SET history_cursor=?,validity_digest=?,
                    agent_revision=?,compatibility_digest=?,availability='AVAILABLE',logical_status='CURRENT',
                    created_by_lease_id=?,created_generation=?,provenance_json=?,last_used_at=?,
                    invalidated_at=NULL,invalidation_reason=NULL WHERE id=?""",
                    (history_cursor, validity_digest, agent.current_revision, compatibility_digest,
                     lease_id, generation, _canonical(dict(provenance)), now, identifier))
            else:
                self.repository.execute("""INSERT INTO native_session_handles
                (id,agent_id,project_id,provider,worker_id,native_reference,history_cursor,validity_digest,
                 agent_revision,compatibility_digest,availability,logical_status,created_by_lease_id,
                 created_generation,provenance_json,created_at,last_used_at,invalidated_at,invalidation_reason)
                VALUES(?,?,?,?,?,?,?,?,?,?,'AVAILABLE','CURRENT',?,?,?,?,?,NULL,NULL)""",
                    (identifier, agent.id, agent.project_id, provider, lease["worker_id"], native_reference,
                     history_cursor, validity_digest, agent.current_revision, compatibility_digest,
                     lease_id, generation, _canonical(dict(provenance)), now, now))
        return self.repository.query_one("SELECT * FROM native_session_handles WHERE id=?", (identifier,)) or {}

    def invalidate(self, handle_id: str, *, reason: str, ambiguous: bool = False) -> None:
        availability = "AMBIGUOUS" if ambiguous else "INVALID"
        self.repository.execute("""UPDATE native_session_handles SET availability=?,logical_status='INVALID',
            invalidated_at=?,invalidation_reason=? WHERE id=?""", (availability, _now(), reason, handle_id))


class ContinuityService:
    """Auditable decision made only after neutral worker selection."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        self.handles = NativeSessionService(repository)

    def decide(self, *, lease_id: str, token: str, generation: int, history_cursor: int,
               revision: int, validity_digest: str, compatibility_digest: str,
               manifest_id: str | None = None, initial: bool = False) -> dict[str, Any]:
        lease = AgentLeaseService(self.repository).assert_fence(lease_id, token, generation)
        handle = self.handles.reusable(agent_id=str(lease["agent_id"]), worker_id=str(lease["worker_id"]),
            history_cursor=history_cursor, revision=revision, validity_digest=validity_digest,
            compatibility_digest=compatibility_digest)
        if handle:
            mode, reason = "RESUME", "CURRENT_LOCAL_HANDLE"
        else:
            mode, reason = ("INITIAL", "NO_PRIOR_HISTORY") if initial else ("RECONSTRUCT", "NO_CURRENT_LOCAL_HANDLE")
        identifier = str(uuid.uuid4())
        self.repository.execute("""INSERT INTO agent_continuity_decisions
            (id,agent_id,project_id,lease_id,generation,worker_id,mode,handle_id,manifest_id,
             history_cursor,validity_digest,reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (identifier, lease["agent_id"], lease["project_id"], lease_id, generation, lease["worker_id"],
             mode, handle["id"] if handle else None, manifest_id, history_cursor, validity_digest, reason, _now()))
        return self.repository.query_one("SELECT * FROM agent_continuity_decisions WHERE id=?", (identifier,)) or {}
