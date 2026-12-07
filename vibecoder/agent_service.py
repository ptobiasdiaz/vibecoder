"""Internal application service for permanent, project-owned agents.

This module intentionally exposes no CLI or control-protocol operations.
Official mutations will be authorized by approved plans in M07.4.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from .domain import (Agent, AgentDefinitionRevision, AgentKind,
                     AgentLifecycleEvent, AgentOriginKind, AgentStatus)
from .errors import ConflictError, NotFoundError, ValidationError
from .github_identity import utc_now
from .sqlite import SQLiteRepository


AGENT_IDENTIFIER_PATTERN = r"[a-z](?:[a-z0-9-]{0,62}[a-z0-9])?"
# JSON Schema regular expressions search by default.  The final negative
# look-ahead is an ECMA-compatible absolute-end assertion; unlike `$`, it does
# not accept a value with a trailing newline.
AGENT_IDENTIFIER_JSON_PATTERN = "^" + AGENT_IDENTIFIER_PATTERN + "(?![\\s\\S])"
AGENT_IDENTIFIER = re.compile(AGENT_IDENTIFIER_PATTERN + r"\Z")
AGENT_IDENTIFIER_MIN_LENGTH = 1
AGENT_IDENTIFIER_MAX_LENGTH = 64
MAX_NAME = 200
MAX_ROLE = 4000
MAX_ITEMS = 128
MAX_ITEM = 4000

MAIN_NAME = "Agente principal"
MAIN_ROLE = "Coordinación permanente y planificación global del proyecto."
MAIN_RESPONSIBILITIES = (
    "Interpretar las solicitudes de los usuarios.",
    "Mantener conversaciones con los usuarios.",
    "Elaborar planes.",
    "Identificar dependencias entre tareas.",
    "Coordinar la arquitectura general del proyecto.",
    "Proponer la creación de agentes especializados.",
    "Proponer modificaciones de las responsabilidades de los agentes.",
    "Proponer el archivado y la reactivación de agentes.",
    "Asignar tareas a los agentes.",
    "Delegar conversaciones cuando corresponda.",
    "Ejecutar tareas cuando no corresponda asignarlas a otro agente.",
)
MAIN_EXCLUSIONS: tuple[str, ...] = ()


def instruction_path(identifier: str) -> str:
    validate_identifier(identifier)
    return f".vibecoder/agents/{identifier}/AGENTS.md"


def validate_identifier(identifier: str) -> str:
    if not isinstance(identifier, str) or not AGENT_IDENTIFIER.fullmatch(identifier):
        raise ValidationError("identificador de agente inválido")
    return identifier


def validate_instruction_path(identifier: str, value: str) -> str:
    expected = instruction_path(identifier)
    if value != expected:
        raise ValidationError(f"la ruta de instrucciones debe ser {expected}")
    return value


def _text(value: str, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} no puede estar vacío")
    value = value.strip()
    if len(value) > limit:
        raise ValidationError(f"{field} excede el límite de almacenamiento")
    return value


def _items(values: Sequence[str], field: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ValidationError(f"{field} debe ser una colección ordenada")
    result = tuple(_text(item, field, MAX_ITEM) for item in values)
    if len(result) > MAX_ITEMS:
        raise ValidationError(f"{field} contiene demasiados elementos")
    if len(set(result)) != len(result):
        raise ValidationError(f"{field} contiene duplicados")
    return result


def _provenance(kind: AgentOriginKind | str, values: Mapping[str, Any]) -> tuple[AgentOriginKind, dict[str, Any]]:
    try:
        origin_kind = AgentOriginKind(kind)
    except ValueError as exc:
        raise ValidationError("procedencia de agente inválida") from exc
    if not isinstance(values, Mapping):
        raise ValidationError("procedencia inválida")
    payload = dict(values)
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError("procedencia no serializable") from exc
    if len(encoded.encode("utf-8")) > 16 * 1024:
        raise ValidationError("procedencia excesivamente grande")
    return origin_kind, payload


class AgentService:
    """Internal source of truth for permanent agent identities and definitions."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository

    def create_main(self, project_id: str, *, actor: str,
                    correlation_id: str | None = None) -> Agent:
        existing = self.repository.query_one(
            "SELECT id FROM agents WHERE project_id=? AND identifier='main'", (project_id,))
        if existing:
            agent = self.get(str(existing["id"]))
            if agent.kind is not AgentKind.MAIN:
                raise ConflictError("el identificador main no pertenece al agente principal")
            return agent
        provenance = {"operation": "project_registration", "actor": _text(actor, "actor", 256)}
        if correlation_id:
            provenance["correlation_id"] = _text(correlation_id, "correlation_id", 256)
        try:
            return self._create(project_id, "main", AgentKind.MAIN, MAIN_NAME, MAIN_ROLE,
                                MAIN_RESPONSIBILITIES, MAIN_EXCLUSIONS,
                                AgentOriginKind.PROJECT_REGISTRATION, provenance)
        except ConflictError:
            # A concurrent registration may have committed the same mandatory
            # main agent after our initial read.  Converge only when that exact
            # invariant is now satisfied; every other conflict remains visible.
            row = self.repository.query_one(
                "SELECT id FROM agents WHERE project_id=? AND identifier='main'", (project_id,))
            if not row:
                raise
            return self.get(str(row["id"]))

    def create_specialist(self, project_id: str, identifier: str, *, name: str,
                          role: str, responsibilities: Sequence[str],
                          exclusions: Sequence[str], origin_kind: AgentOriginKind | str,
                          provenance: Mapping[str, Any]) -> Agent:
        identifier = validate_identifier(identifier)
        if identifier == "main":
            raise ValidationError("main es un identificador reservado")
        return self._create(project_id, identifier, AgentKind.SPECIALIST, name, role,
                            responsibilities, exclusions, origin_kind, provenance)

    def _create(self, project_id: str, identifier: str, kind: AgentKind,
                name: str, role: str, responsibilities: Sequence[str],
                exclusions: Sequence[str], origin_kind: AgentOriginKind | str,
                provenance: Mapping[str, Any]) -> Agent:
        if not self.repository.query_one("SELECT 1 FROM projects WHERE id=?", (project_id,)):
            raise NotFoundError("proyecto no encontrado")
        identifier = validate_identifier(identifier)
        path = instruction_path(identifier)
        name = _text(name, "name", MAX_NAME)
        role = _text(role, "role", MAX_ROLE)
        responsibilities = _items(responsibilities, "responsibilities")
        exclusions = _items(exclusions, "exclusions")
        origin_kind, origin = _provenance(origin_kind, provenance)
        agent_id, revision_id, now = str(uuid.uuid4()), str(uuid.uuid4()), utc_now()
        origin_json = self._json(origin)
        with self.repository.transaction():
            self.repository.execute(
                "INSERT INTO agents(id,project_id,identifier,kind,status,instruction_path,current_revision,origin_kind,origin_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (agent_id, project_id, identifier, kind.value, AgentStatus.ACTIVE.value,
                 path, 1, origin_kind.value, origin_json, now, now))
            self.repository.execute(
                "INSERT INTO agent_definition_revisions(id,agent_id,revision,name,role,responsibilities_json,exclusions_json,instruction_path,provenance_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (revision_id, agent_id, 1, name, role, self._json(responsibilities),
                 self._json(exclusions), path, origin_json, now))
            self._lifecycle(agent_id, "CREATE", None, AgentStatus.ACTIVE, origin, now)
        return self.get(agent_id)

    def get(self, agent_id: str) -> Agent:
        row = self.repository.query_one("SELECT * FROM agents WHERE id=?", (agent_id,))
        if not row:
            raise NotFoundError("agente no encontrado")
        return self._agent(row)

    def get_by_identifier(self, project_id: str, identifier: str) -> Agent:
        identifier = validate_identifier(identifier)
        row = self.repository.query_one(
            "SELECT * FROM agents WHERE project_id=? AND identifier=?", (project_id, identifier))
        if not row:
            raise NotFoundError("agente no encontrado")
        return self._agent(row)

    def get_main(self, project_id: str) -> Agent:
        agent = self.get_by_identifier(project_id, "main")
        if agent.kind is not AgentKind.MAIN:
            raise ConflictError("el proyecto no tiene un agente principal válido")
        return agent

    def list(self, project_id: str, *, status: AgentStatus | str | None = None) -> list[Agent]:
        if not self.repository.query_one("SELECT 1 FROM projects WHERE id=?", (project_id,)):
            raise NotFoundError("proyecto no encontrado")
        parameters: list[object] = [project_id]
        sql = "SELECT * FROM agents WHERE project_id=?"
        if status is not None:
            try:
                value = AgentStatus(status).value
            except ValueError as exc:
                raise ValidationError("estado de agente inválido") from exc
            sql += " AND status=?"; parameters.append(value)
        sql += " ORDER BY identifier"
        return [self._agent(row) for row in self.repository.query_all(sql, parameters)]

    def current_definition(self, agent_id: str) -> AgentDefinitionRevision:
        agent = self.get(agent_id)
        return self.revision(agent_id, agent.current_revision)

    def revision(self, agent_id: str, revision: int) -> AgentDefinitionRevision:
        row = self.repository.query_one(
            "SELECT * FROM agent_definition_revisions WHERE agent_id=? AND revision=?",
            (agent_id, revision))
        if not row:
            raise NotFoundError("revisión de agente no encontrada")
        return self._definition(row)

    def revisions(self, agent_id: str) -> list[AgentDefinitionRevision]:
        self.get(agent_id)
        return [self._definition(row) for row in self.repository.query_all(
            "SELECT * FROM agent_definition_revisions WHERE agent_id=? ORDER BY revision", (agent_id,))]

    def update_definition(self, agent_id: str, *, expected_revision: int,
                          name: str, role: str, responsibilities: Sequence[str],
                          exclusions: Sequence[str], provenance: Mapping[str, Any]) -> AgentDefinitionRevision:
        agent = self.get(agent_id)
        if agent.current_revision != expected_revision:
            raise ConflictError("la definición del agente fue modificada por otra operación")
        name = _text(name, "name", MAX_NAME); role = _text(role, "role", MAX_ROLE)
        responsibilities = _items(responsibilities, "responsibilities")
        exclusions = _items(exclusions, "exclusions")
        _, source = _provenance(agent.origin_kind, provenance)
        current = self.current_definition(agent_id)
        if agent.kind is AgentKind.MAIN and not all(
                required in responsibilities for required in MAIN_RESPONSIBILITIES):
            raise ValidationError("la definición de main debe conservar sus responsabilidades fundamentales")
        if (name, role, responsibilities, exclusions) == (
                current.name, current.role, current.responsibilities, current.exclusions):
            return current
        next_revision, revision_id, now = expected_revision + 1, str(uuid.uuid4()), utc_now()
        with self.repository.transaction():
            changed = self.repository.connection.execute(
                "UPDATE agents SET current_revision=?,updated_at=? WHERE id=? AND current_revision=?",
                (next_revision, now, agent_id, expected_revision))
            if changed.rowcount != 1:
                raise ConflictError("la definición del agente fue modificada por otra operación")
            self.repository.execute(
                "INSERT INTO agent_definition_revisions(id,agent_id,revision,name,role,responsibilities_json,exclusions_json,instruction_path,provenance_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (revision_id, agent_id, next_revision, name, role,
                 self._json(responsibilities), self._json(exclusions),
                 agent.instruction_path, self._json(source), now))
        return self.revision(agent_id, next_revision)

    def archive(self, agent_id: str, *, provenance: Mapping[str, Any]) -> Agent:
        agent = self.get(agent_id)
        if agent.kind is AgentKind.MAIN:
            raise ConflictError("main no puede archivarse")
        if agent.status is AgentStatus.ARCHIVED:
            return agent
        self.assert_archivable(agent_id)
        return self._transition(agent, AgentStatus.ARCHIVED, "ARCHIVE", provenance)

    def assert_archivable(self, agent_id: str) -> None:
        """Validate the operational precondition without changing lifecycle state."""
        agent = self.get(agent_id)
        if agent.kind is AgentKind.MAIN:
            raise ConflictError("main no puede archivarse")
        if self._has_pending_work(agent_id):
            raise ConflictError("el agente tiene tareas o ejecuciones pendientes")

    def reactivate(self, agent_id: str, *, provenance: Mapping[str, Any]) -> Agent:
        agent = self.get(agent_id)
        if agent.status is AgentStatus.ACTIVE:
            return agent
        return self._transition(agent, AgentStatus.ACTIVE, "REACTIVATE", provenance)

    def lifecycle_events(self, agent_id: str) -> list[AgentLifecycleEvent]:
        self.get(agent_id)
        return [self._event(row) for row in self.repository.query_all(
            "SELECT * FROM agent_lifecycle_events WHERE agent_id=? ORDER BY created_at,id", (agent_id,))]

    def _transition(self, agent: Agent, status: AgentStatus, operation: str,
                    provenance: Mapping[str, Any]) -> Agent:
        _, source = _provenance(agent.origin_kind, provenance)
        now = utc_now()
        with self.repository.transaction():
            changed = self.repository.connection.execute(
                "UPDATE agents SET status=?,updated_at=? WHERE id=? AND status=?",
                (status.value, now, agent.id, agent.status.value))
            if changed.rowcount != 1:
                raise ConflictError("el estado del agente fue modificado por otra operación")
            self._lifecycle(agent.id, operation, agent.status, status, source, now)
        return self.get(agent.id)

    def _has_pending_work(self, agent_id: str) -> bool:
        task = self.repository.query_one(
            "SELECT 1 FROM tasks WHERE agent_id=? AND status NOT IN ('COMPLETED','CANCELLED','FAILED') LIMIT 1",
            (agent_id,))
        execution = self.repository.query_one(
            "SELECT 1 FROM provider_sessions s JOIN provider_executions e ON e.session_id=s.id WHERE s.agent_id=? AND (e.state<>'FINISHED' OR e.outcome='UNKNOWN') LIMIT 1",
            (agent_id,))
        lease = self.repository.query_one(
            "SELECT 1 FROM agent_execution_leases WHERE agent_id=? AND status IN ('RESERVED','ACTIVE','UNKNOWN') LIMIT 1",
            (agent_id,))
        return bool(task or execution or lease)

    def _lifecycle(self, agent_id: str, operation: str, previous: AgentStatus | None,
                   current: AgentStatus, provenance: Mapping[str, Any], now: str) -> None:
        self.repository.execute(
            "INSERT INTO agent_lifecycle_events(id,agent_id,operation,from_status,to_status,provenance_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), agent_id, operation,
             previous.value if previous else None, current.value,
             self._json(provenance), now))

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def _agent(cls, row: Mapping[str, Any]) -> Agent:
        return Agent(str(row["id"]), str(row["project_id"]), str(row["identifier"]),
                     AgentKind(str(row["kind"])), AgentStatus(str(row["status"])),
                     str(row["instruction_path"]), int(row["current_revision"]),
                     str(row["created_at"]), str(row["updated_at"]),
                     AgentOriginKind(str(row["origin_kind"])),
                     json.loads(str(row["origin_json"])))

    @classmethod
    def _definition(cls, row: Mapping[str, Any]) -> AgentDefinitionRevision:
        return AgentDefinitionRevision(
            str(row["id"]), str(row["agent_id"]), int(row["revision"]),
            str(row["name"]), str(row["role"]),
            tuple(json.loads(str(row["responsibilities_json"]))),
            tuple(json.loads(str(row["exclusions_json"]))),
            str(row["instruction_path"]),
            json.loads(str(row["provenance_json"])), str(row["created_at"]))

    @classmethod
    def _event(cls, row: Mapping[str, Any]) -> AgentLifecycleEvent:
        return AgentLifecycleEvent(
            str(row["id"]), str(row["agent_id"]), str(row["operation"]),
            AgentStatus(str(row["from_status"])) if row["from_status"] else None,
            AgentStatus(str(row["to_status"])),
            json.loads(str(row["provenance_json"])), str(row["created_at"]))
