"""Strict M07.4 planning contract and projected agent catalogue."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from .agent_service import MAIN_RESPONSIBILITIES, AgentService, validate_identifier
from .domain import AgentStatus
from .errors import ConflictError, ValidationError
from .sqlite import SQLiteRepository

CONTRACT_VERSION = 2
TASK_ID_LIMIT = 64


@dataclass(frozen=True)
class PlannedTask:
    logical_id: str
    title: str
    description: str
    agent: str
    dependencies: tuple[str, ...]
    acceptance: tuple[str, ...]


@dataclass(frozen=True)
class AgentOperation:
    operation: str
    identifier: str
    expected_revision: int | None
    payload: Mapping[str, Any]
    justification: str


@dataclass(frozen=True)
class ValidatedPlan:
    canonical: Mapping[str, Any]
    operations: tuple[AgentOperation, ...]
    tasks: tuple[PlannedTask, ...]


class MultiAgentPlanService:
    """Build catalogues and validate plans without changing official state."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        self.agents = AgentService(repository)

    def catalog(self, project_id: str, *, maximum_bytes: int = 131_072) -> tuple[dict[str, Any], str]:
        entries: list[dict[str, Any]] = []
        for agent in self.agents.list(project_id):
            definition = self.agents.current_definition(agent.id)
            entries.append({
                "uuid": agent.id, "identifier": agent.identifier, "kind": agent.kind.value,
                "status": agent.status.value, "name": definition.name, "role": definition.role,
                "responsibilities": list(definition.responsibilities),
                "exclusions": list(definition.exclusions), "revision": agent.current_revision,
                "instruction_path": agent.instruction_path,
                "origin": {"kind": agent.origin_kind.value, "provenance": dict(agent.origin)},
            })
        value = {"version": 1, "project_id": project_id, "agents": entries}
        encoded = canonical_json(value)
        if len(encoded.encode("utf-8")) > maximum_bytes:
            raise ValidationError("el catálogo oficial no cabe en el presupuesto de planificación")
        return value, hashlib.sha256(encoded.encode()).hexdigest()

    def validate(self, project_id: str, value: Any) -> ValidatedPlan:
        if not isinstance(value, dict) or set(value) != {
                "version", "objective", "description", "architecture_decisions",
                "agent_operations", "tasks"}:
            raise ValidationError("contrato de plan v2 inválido")
        if value["version"] != CONTRACT_VERSION:
            raise ValidationError("versión de contrato de plan no soportada")
        objective = self._text(value["objective"], "objective")
        description = self._text(value["description"], "description", allow_empty=True)
        decisions = self._strings(value["architecture_decisions"], "architecture_decisions")
        if not isinstance(value["agent_operations"], list) or not isinstance(value["tasks"], list):
            raise ValidationError("operaciones o tareas inválidas")
        if not value["agent_operations"] and not value["tasks"]:
            raise ValidationError("un plan ejecutable no puede estar vacío")

        current = {a.identifier: a for a in self.agents.list(project_id)}
        projected = {k: {"agent": a, "status": a.status, "revision": a.current_revision}
                     for k, a in current.items()}
        operations: list[AgentOperation] = []
        operated: set[str] = set()
        canonical_ops: list[dict[str, Any]] = []
        for raw in value["agent_operations"]:
            op = self._operation(raw, current, projected, operated)
            operations.append(op)
            canonical_ops.append(dict(op.payload))

        tasks: list[PlannedTask] = []
        names: set[str] = set()
        canonical_tasks: list[dict[str, Any]] = []
        for raw in value["tasks"]:
            if not isinstance(raw, dict) or set(raw) != {"id","title","description","agent","dependencies","acceptance"}:
                raise ValidationError("tarea de plan inválida")
            logical = str(raw["id"]).casefold()
            if not logical or len(logical) > TASK_ID_LIMIT or not logical[0].isalpha() or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in logical) or logical in names:
                raise ValidationError("identificador de tarea inválido o duplicado")
            agent_id = validate_identifier(str(raw["agent"]))
            state = projected.get(agent_id)
            if state is None or state["status"] is not AgentStatus.ACTIVE:
                raise ValidationError("la tarea no tiene un agente ACTIVE en el estado proyectado")
            dependencies = tuple(str(x).casefold() for x in self._strings(raw["dependencies"], "dependencies"))
            acceptance = tuple(self._strings(raw["acceptance"], "acceptance"))
            task = PlannedTask(logical, self._text(raw["title"], "title"),
                               self._text(raw["description"], "description"), agent_id,
                               dependencies, acceptance)
            names.add(logical); tasks.append(task)
            canonical_tasks.append({"id": logical, "title": task.title, "description": task.description,
                                    "agent": agent_id, "dependencies": list(dependencies),
                                    "acceptance": list(acceptance)})
        if any(dep not in names for task in tasks for dep in task.dependencies):
            raise ValidationError("dependencia inexistente")
        by = {task.logical_id: task for task in tasks}; visiting: set[str] = set(); done: set[str] = set()
        def visit(name: str) -> None:
            if name in visiting: raise ValidationError("el DAG contiene un ciclo")
            if name in done: return
            visiting.add(name)
            for dependency in by[name].dependencies: visit(dependency)
            visiting.remove(name); done.add(name)
        for name in sorted(names): visit(name)
        canonical = {"version": CONTRACT_VERSION, "objective": objective, "description": description,
                     "architecture_decisions": decisions, "agent_operations": canonical_ops,
                     "tasks": canonical_tasks}
        return ValidatedPlan(canonical, tuple(operations), tuple(tasks))

    def _operation(self, raw: Any, current: Mapping[str, Any], projected: dict[str, dict[str, Any]], operated: set[str]) -> AgentOperation:
        if not isinstance(raw, dict) or raw.get("operation") not in {"create","update","archive","reactivate"}:
            raise ValidationError("operación de agente desconocida")
        operation = str(raw["operation"]); identifier = validate_identifier(str(raw.get("identifier", "")))
        if identifier in operated: raise ValidationError("solo se admite una operación por agente y plan")
        operated.add(identifier)
        definition_keys = {"operation","identifier","expected_revision","name","role","responsibilities","exclusions","justification"}
        lifecycle_keys = {"operation","identifier","expected_revision","justification"}
        expected: int | None = None
        if operation == "create":
            expected_keys = definition_keys - {"expected_revision"}
            if set(raw) != expected_keys or identifier == "main" or identifier in current:
                raise ValidationError("creación de especialista inválida")
            self._definition(raw)
            projected[identifier] = {"agent": None, "status": AgentStatus.ACTIVE, "revision": 1}
        else:
            if set(raw) != (definition_keys if operation == "update" else lifecycle_keys):
                raise ValidationError("operación de agente inválida")
            agent = current.get(identifier)
            if agent is None: raise ValidationError("agente referenciado inexistente")
            expected = raw["expected_revision"]
            if not isinstance(expected, int) or expected != agent.current_revision:
                raise ConflictError("la revisión esperada del agente no coincide")
            if operation == "update":
                self._definition(raw)
                if identifier == "main" and not all(x in raw["responsibilities"] for x in MAIN_RESPONSIBILITIES):
                    raise ValidationError("main debe conservar sus responsabilidades fundamentales")
                projected[identifier]["revision"] = expected + 1
            elif identifier == "main":
                raise ValidationError("main no admite transiciones de ciclo de vida")
            elif operation == "archive":
                if agent.status is not AgentStatus.ACTIVE: raise ValidationError("solo un agente ACTIVE puede archivarse")
                self.agents.assert_archivable(agent.id)
                projected[identifier]["status"] = AgentStatus.ARCHIVED
            else:
                if agent.status is not AgentStatus.ARCHIVED: raise ValidationError("solo un agente ARCHIVED puede reactivarse")
                projected[identifier]["status"] = AgentStatus.ACTIVE
        justification = self._text(raw.get("justification"), "justification")
        payload = dict(raw)
        return AgentOperation(operation, identifier, expected, payload, justification)

    def _definition(self, raw: Mapping[str, Any]) -> None:
        self._text(raw.get("name"), "name"); self._text(raw.get("role"), "role")
        self._strings(raw.get("responsibilities"), "responsibilities", nonempty=True)
        self._strings(raw.get("exclusions"), "exclusions")

    @staticmethod
    def _text(value: Any, name: str, *, allow_empty: bool = False) -> str:
        if not isinstance(value, str) or len(value) > 16_384 or (not allow_empty and not value.strip()):
            raise ValidationError(f"{name} inválido")
        return value

    @classmethod
    def _strings(cls, value: Any, name: str, *, nonempty: bool = False) -> list[str]:
        if not isinstance(value, list) or len(value) > 256 or (nonempty and not value):
            raise ValidationError(f"{name} inválido")
        return [cls._text(item, name) for item in value]


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
