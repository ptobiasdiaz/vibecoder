"""Provider-neutral, append-only conversation history owned by permanent agents."""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .agent_service import AgentService
from .errors import ConflictError, NotFoundError, ValidationError
from .sqlite import SQLiteRepository

EVENT_TYPES = frozenset({"TURN_STARTED", "PROMPT", "INSTRUCTIONS", "RESPONSE",
    "TOOL_REQUESTED", "TOOL_STARTED", "TOOL_RESULT", "FILE_CHANGE",
    "APPROVAL_REQUESTED", "APPROVAL_DECIDED", "ERROR", "METRICS",
    "TURN_FINISHED", "INTERRUPTED", "UNKNOWN_EVENT"})
EVENT_ORIGINS = frozenset({"VIBECODER", "PROVIDER", "RECOVERY"})
CAPTURE_STATES = frozenset({"IN_PROGRESS", "COMPLETE", "INCOMPLETE", "UNKNOWN"})
OUTCOMES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN",
                      "WAITING_AUTH", "WAITING_QUOTA", "UNSUPPORTED"})
MAX_EVENT_BYTES = 256 * 1024
MAX_PAGE = 100
REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(r"(?:authorization|cookie|password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)", re.I)
_TEXT_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|token|authorization)\s*[:=]?\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{16,})\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RedactionResult:
    value: Any
    count: int


class HistoryRedactor:
    """Deterministic best-effort redaction applied before SQLite persistence."""

    def __init__(self, known_secrets: Sequence[str] = ()):
        self.known = tuple(x for x in known_secrets if isinstance(x, str) and len(x) >= 6)

    def redact(self, value: Any, *, field: str | None = None) -> RedactionResult:
        if field and _SENSITIVE_KEY.search(field) and not field.casefold().endswith("_tokens"):
            return RedactionResult(REDACTED, 1)
        if isinstance(value, Mapping):
            result, count = {}, 0
            for key, item in value.items():
                clean = self.redact(item, field=str(key))
                result[str(key)] = clean.value; count += clean.count
            return RedactionResult(result, count)
        if isinstance(value, (list, tuple)):
            values, count = [], 0
            for item in value:
                clean = self.redact(item); values.append(clean.value); count += clean.count
            return RedactionResult(values, count)
        if isinstance(value, bytes):
            return RedactionResult({"omitted": "binary", "size": len(value)}, 1)
        if not isinstance(value, str):
            return RedactionResult(value, 0)
        text, count = value, 0
        for secret in self.known:
            occurrences = text.count(secret)
            if occurrences:
                text = text.replace(secret, REDACTED); count += occurrences
        for pattern in _TEXT_PATTERNS:
            text, changed = pattern.subn(REDACTED, text); count += changed
        # Remove credentials embedded in ordinary URLs while preserving their utility.
        def clean_url(match: re.Match[str]) -> str:
            nonlocal count
            try:
                split = urlsplit(match.group(0))
                if split.username is None: return match.group(0)
                host = split.hostname or ""
                if split.port: host += f":{split.port}"
                count += 1
                return urlunsplit((split.scheme, f"{REDACTED}@{host}", split.path, split.query, split.fragment))
            except ValueError:
                return REDACTED
        text = re.sub(r"https?://[^\s<>'\"]+", clean_url, text)
        return RedactionResult(text, count)


class HistoryService:
    """Application API; callers never manipulate history tables directly."""

    def __init__(self, repository: SQLiteRepository, *, redactor: HistoryRedactor | None = None):
        self.repository = repository
        self.redactor = redactor or HistoryRedactor()
        self.agents = AgentService(repository)

    def conversation(self, agent_id: str, operation_key: str, *, operation_type: str,
                     issue_number: int | None = None, plan_revision_id: str | None = None,
                     task_id: str | None = None) -> dict[str, Any]:
        agent = self.agents.get(agent_id)
        if not operation_key or len(operation_key) > 512: raise ValidationError("operation_key inválida")
        if not operation_type or len(operation_type) > 64: raise ValidationError("operation_type inválido")
        existing = self.repository.query_one(
            "SELECT * FROM agent_conversations WHERE agent_id=? AND operation_key=?", (agent_id, operation_key))
        if existing: return existing
        identifier, now = str(uuid.uuid4()), _now()
        try:
            self.repository.execute("INSERT INTO agent_conversations VALUES(?,?,?,?,?,?,?,?,?,?)",
                (identifier, agent_id, agent.project_id, operation_key, operation_type,
                 issue_number, plan_revision_id, task_id, now, now))
        except ConflictError:
            existing = self.repository.query_one(
                "SELECT * FROM agent_conversations WHERE agent_id=? AND operation_key=?", (agent_id, operation_key))
            if existing: return existing
            raise
        return self.repository.query_one("SELECT * FROM agent_conversations WHERE id=?", (identifier,)) or {}

    def begin_turn(self, conversation_id: str, *, worker_id: str | None, provider: str,
                   prompt: str, instructions: str | None = None,
                   requested_model: str | None = None, issue_number: int | None = None,
                   plan_revision_id: str | None = None, task_id: str | None = None,
                   attempt_id: str | None = None, execution_id: str | None = None,
                   lease_id: str | None = None, fencing_generation: int | None = None,
                   continuity_mode: str | None = None, native_handle_id: str | None = None,
                   reconstruction_manifest_id: str | None = None) -> dict[str, Any]:
        conversation = self.repository.query_one("SELECT * FROM agent_conversations WHERE id=?", (conversation_id,))
        if not conversation: raise NotFoundError("conversación no encontrada")
        agent = self.agents.get(str(conversation["agent_id"])); identifier, now = str(uuid.uuid4()), _now()
        with self.repository.transaction():
            self.repository.execute("""INSERT INTO agent_conversation_turns
                (id,conversation_id,agent_id,project_id,agent_revision,issue_number,plan_revision_id,task_id,attempt_id,execution_id,worker_id,provider,requested_model,effective_model,native_session_ref,native_turn_ref,lease_id,fencing_generation,continuity_mode,native_handle_id,reconstruction_manifest_id,started_at,finished_at,duration_ms,outcome,capture_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?,?,?,?,?, ?,NULL,NULL,NULL,'IN_PROGRESS',?,?)""",
                (identifier, conversation_id, agent.id, agent.project_id, agent.current_revision,
                 issue_number if issue_number is not None else conversation["issue_number"],
                 plan_revision_id or conversation["plan_revision_id"], task_id or conversation["task_id"],
                 attempt_id, execution_id, worker_id, provider, requested_model,
                 lease_id, fencing_generation, continuity_mode, native_handle_id,
                 reconstruction_manifest_id, now, now, now))
            self.append(identifier, "TURN_STARTED", "VIBECODER", {"provider": provider})
            if instructions is not None:
                self.append(identifier, "INSTRUCTIONS", "VIBECODER", {"text": instructions})
            self.append(identifier, "PROMPT", "VIBECODER", {"text": prompt})
        return self.turn(identifier)

    def append(self, turn_id: str, event_type: str, origin: str, payload: Any, *,
               correlation: Mapping[str, Any] | None = None, provider_event_type: str | None = None,
               deduplication_key: str | None = None, observed_at: str | None = None) -> dict[str, Any]:
        if event_type not in EVENT_TYPES: raise ValidationError("tipo de evento histórico inválido")
        if origin not in EVENT_ORIGINS: raise ValidationError("origen de evento histórico inválido")
        with self.repository.transaction():
            turn = self.repository.query_one("SELECT * FROM agent_conversation_turns WHERE id=?", (turn_id,))
            if not turn: raise NotFoundError("turno no encontrado")
            if deduplication_key:
                previous = self.repository.query_one(
                    "SELECT * FROM agent_history_events WHERE turn_id=? AND deduplication_key=?", (turn_id, deduplication_key))
                if previous: return self._event(previous)
            clean = self.redactor.redact(payload); clean_correlation = self.redactor.redact(dict(correlation or {}))
            encoded = json.dumps(clean.value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            original_size = len(encoded.encode("utf-8")); status = "COMPLETE"
            if original_size > MAX_EVENT_BYTES:
                # JSON remains valid and the omission is explicit; no arbitrary binary is stored.
                preview = encoded.encode("utf-8")[:MAX_EVENT_BYTES // 2].decode("utf-8", "ignore")
                encoded = json.dumps({"truncated_text": preview, "notice": "content exceeded history limit"},
                                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                status = "TRUNCATED"
            seq = int(self.repository.query_one(
                "SELECT COALESCE(max(agent_sequence),0)+1 AS n FROM agent_history_events WHERE agent_id=?",
                (turn["agent_id"],))["n"])
            turn_seq = int(self.repository.query_one(
                "SELECT COALESCE(max(turn_sequence),0)+1 AS n FROM agent_history_events WHERE turn_id=?",
                (turn_id,))["n"])
            identifier = str(uuid.uuid4()); when = observed_at or _now()
            self.repository.execute("""INSERT INTO agent_history_events
                (id,agent_id,project_id,conversation_id,turn_id,agent_sequence,turn_sequence,event_type,origin,observed_at,payload_json,correlation_json,provider_event_type,deduplication_key,content_status,original_size,stored_size,redacted,redaction_count)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (identifier, turn["agent_id"], turn["project_id"], turn["conversation_id"], turn_id,
                 seq, turn_seq, event_type, origin, when, encoded,
                 json.dumps(clean_correlation.value, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 provider_event_type, deduplication_key, status, original_size,
                 len(encoded.encode("utf-8")), int(clean.count + clean_correlation.count > 0),
                 clean.count + clean_correlation.count))
            self.repository.execute("UPDATE agent_conversations SET last_activity_at=? WHERE id=?",
                                    (when, turn["conversation_id"]))
        return self._event(self.repository.query_one("SELECT * FROM agent_history_events WHERE id=?", (identifier,)) or {})

    def metrics(self, turn_id: str, values: Mapping[str, int | None], *, observed_at: str | None = None) -> dict[str, Any]:
        allowed = {"input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens", "total_tokens"}
        if set(values) - allowed: raise ValidationError("métrica desconocida")
        normalized = {key: values.get(key) for key in allowed}
        if any(value is not None and (not isinstance(value, int) or value < 0) for value in normalized.values()):
            raise ValidationError("contador de tokens inválido")
        when = observed_at or _now()
        with self.repository.transaction():
            self.append(turn_id, "METRICS", "PROVIDER", normalized, observed_at=observed_at)
            self.repository.execute("""INSERT INTO agent_turn_metrics
                (turn_id,input_tokens,output_tokens,cached_input_tokens,reasoning_tokens,total_tokens,observed_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(turn_id) DO UPDATE SET
                input_tokens=excluded.input_tokens,output_tokens=excluded.output_tokens,
                cached_input_tokens=excluded.cached_input_tokens,reasoning_tokens=excluded.reasoning_tokens,
                total_tokens=excluded.total_tokens,observed_at=excluded.observed_at""",
                (turn_id, normalized["input_tokens"], normalized["output_tokens"], normalized["cached_input_tokens"],
                 normalized["reasoning_tokens"], normalized["total_tokens"], when))
        return self.repository.query_one("SELECT * FROM agent_turn_metrics WHERE turn_id=?", (turn_id,)) or {}

    def finish(self, turn_id: str, outcome: str, *, capture_status: str = "COMPLETE",
               native_session_ref: str | None = None, native_turn_ref: str | None = None,
               effective_model: str | None = None, error: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if outcome not in OUTCOMES: raise ValidationError("resultado de turno inválido")
        if capture_status not in CAPTURE_STATES - {"IN_PROGRESS"}: raise ValidationError("completitud inválida")
        turn = self.turn(turn_id)
        if turn["capture_status"] != "IN_PROGRESS": return turn
        finished = _now()
        try:
            start = datetime.fromisoformat(str(turn["started_at"])); end = datetime.fromisoformat(finished)
            duration = max(0, int((end - start).total_seconds() * 1000))
        except ValueError: duration = None
        with self.repository.transaction():
            if error: self.append(turn_id, "ERROR", "VIBECODER", dict(error))
            self.append(turn_id, "TURN_FINISHED", "VIBECODER", {"outcome": outcome, "capture_status": capture_status})
            self.repository.execute("""UPDATE agent_conversation_turns SET finished_at=?,duration_ms=?,outcome=?,capture_status=?,
                native_session_ref=?,native_turn_ref=?,effective_model=?,updated_at=? WHERE id=? AND capture_status='IN_PROGRESS'""",
                (finished, duration, outcome, capture_status, native_session_ref, native_turn_ref,
                 effective_model, finished, turn_id))
        return self.turn(turn_id)

    def interrupt(self, turn_id: str, *, reason: str, ambiguous: bool = True) -> dict[str, Any]:
        turn = self.turn(turn_id)
        if turn["capture_status"] != "IN_PROGRESS": return turn
        self.append(turn_id, "INTERRUPTED", "RECOVERY", {"reason": reason, "ambiguous": ambiguous})
        now = _now(); state = "UNKNOWN" if ambiguous else "INCOMPLETE"
        self.repository.execute("UPDATE agent_conversation_turns SET finished_at=?,capture_status=?,outcome=?,updated_at=? WHERE id=?",
            (now, state, "UNKNOWN" if ambiguous else "FAILED", now, turn_id))
        return self.turn(turn_id)

    def recover_interrupted(self) -> int:
        rows = self.repository.query_all("SELECT id FROM agent_conversation_turns WHERE capture_status='IN_PROGRESS'")
        for row in rows: self.interrupt(str(row["id"]), reason="DAEMON_RESTART", ambiguous=True)
        return len(rows)

    def turn(self, turn_id: str) -> dict[str, Any]:
        row = self.repository.query_one("SELECT * FROM agent_conversation_turns WHERE id=?", (turn_id,))
        if not row: raise NotFoundError("turno no encontrado")
        return row

    def history(self, agent_id: str, *, issue_number: int | None = None, task_id: str | None = None,
                attempt_id: str | None = None, conversation_id: str | None = None,
                turn_id: str | None = None, limit: int = 10, before: str | None = None,
                max_cursor: int | None = None) -> dict[str, Any]:
        agent = self.agents.get(agent_id)
        if not 1 <= limit <= MAX_PAGE: raise ValidationError(f"limit debe estar entre 1 y {MAX_PAGE}")
        snapshot = max_cursor
        if snapshot is None:
            snapshot = int(self.repository.query_one(
                "SELECT COALESCE(max(agent_sequence),0) AS n FROM agent_history_events WHERE agent_id=?", (agent_id,))["n"])
        if snapshot < 0: raise ValidationError("max_cursor inválido")
        clauses, parameters = ["t.agent_id=?", "EXISTS(SELECT 1 FROM agent_history_events e WHERE e.turn_id=t.id AND e.agent_sequence<=?)"], [agent_id, snapshot]
        for column, value in (("t.issue_number", issue_number), ("t.task_id", task_id),
                              ("t.attempt_id", attempt_id), ("t.conversation_id", conversation_id),
                              ("t.id", turn_id)):
            if value is not None: clauses.append(f"{column}=?"); parameters.append(value)
        if before: clauses.append("(t.started_at<t2.started_at OR (t.started_at=t2.started_at AND t.id<t2.id))")
        before_join = " JOIN agent_conversation_turns t2 ON t2.id=?" if before else ""
        if before: parameters.insert(0, before)
        sql = ("SELECT t.* FROM agent_conversation_turns t" + before_join + " WHERE " + " AND ".join(clauses) +
               " ORDER BY t.started_at DESC,t.id DESC LIMIT ?")
        parameters.append(limit + 1); selected = self.repository.query_all(sql, parameters)
        has_more = len(selected) > limit; selected = selected[:limit]
        selected.reverse()
        turns = []
        for item in selected:
            events = [self._event(row) for row in self.repository.query_all(
                "SELECT * FROM agent_history_events WHERE turn_id=? AND agent_sequence<=? ORDER BY turn_sequence",
                (item["id"], snapshot))]
            metric_events = [event for event in events if event["event_type"] == "METRICS"]
            metrics = metric_events[-1]["payload"] if metric_events else None
            projected = dict(item)
            if not any(event["event_type"] in {"TURN_FINISHED", "INTERRUPTED"} for event in events):
                projected.update({"finished_at": None, "duration_ms": None, "outcome": None,
                                  "capture_status": "IN_PROGRESS"})
            turns.append({**projected, "events": events, "metrics": metrics})
        conversation_ids=sorted({str(item["conversation_id"]) for item in selected})
        conversations=[self.repository.query_one("SELECT * FROM agent_conversations WHERE id=?",(identifier,))
                       for identifier in conversation_ids]
        return {"format_version": 1, "agent": self._agent_public(agent),
                "filters":{"issue":issue_number,"task":task_id,"attempt":attempt_id,
                           "conversation":conversation_id,"turn":turn_id},
                "max_cursor": snapshot, "conversations":[x for x in conversations if x],
                "turns": turns, "has_more": has_more,
                "next_before": selected[0]["id"] if has_more and selected else None}

    def statistics(self, agent_id: str) -> dict[str, int]:
        self.agents.get(agent_id)
        return {"conversations": int(self.repository.query_one("SELECT count(*) n FROM agent_conversations WHERE agent_id=?", (agent_id,))["n"]),
                "turns": int(self.repository.query_one("SELECT count(*) n FROM agent_conversation_turns WHERE agent_id=?", (agent_id,))["n"]),
                "events": int(self.repository.query_one("SELECT count(*) n FROM agent_history_events WHERE agent_id=?", (agent_id,))["n"]),
                "incomplete_turns": int(self.repository.query_one("SELECT count(*) n FROM agent_conversation_turns WHERE agent_id=? AND capture_status<>'COMPLETE'", (agent_id,))["n"])}

    @staticmethod
    def _event(row: Mapping[str, Any]) -> dict[str, Any]:
        value = dict(row)
        for key in ("payload_json", "correlation_json"):
            value[key[:-5]] = json.loads(value.pop(key))
        value["redacted"] = bool(value["redacted"])
        return value

    @staticmethod
    def _agent_public(agent: Any) -> dict[str, Any]:
        return {"id": agent.id, "project_id": agent.project_id, "identifier": agent.identifier,
                "kind": agent.kind.value, "status": agent.status.value,
                "current_revision": agent.current_revision}
