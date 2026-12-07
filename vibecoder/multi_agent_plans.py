"""Strict M07.4 planning contract and projected agent catalogue."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from .agent_service import (AGENT_IDENTIFIER_JSON_PATTERN,
    AGENT_IDENTIFIER_MAX_LENGTH, AGENT_IDENTIFIER_MIN_LENGTH,
    MAIN_RESPONSIBILITIES, AgentService, validate_identifier)
from .domain import AgentStatus
from .errors import ConflictError, ValidationError
from .sqlite import SQLiteRepository

CONTRACT_VERSION = 2
TASK_ID_LIMIT = 64
MAX_CORRECTIONS = 1


class PlanValidationError(ValidationError):
    """Correctable, deterministic rejection of a complete plan proposal."""

    def __init__(self, code: str, path: str, constraint: str, message: str,
                 value: Any = None):
        self.diagnostics = ({"code":code,"path":path,"category":"PLAN_PROPOSAL",
            "constraint":constraint,"value":_diagnostic_value(value),"message":message},)
        super().__init__(message)


def _diagnostic_value(value: Any) -> Any:
    if value is None or isinstance(value,(bool,int,float)):return value
    if isinstance(value,str):return value[:160]
    if isinstance(value,(list,dict)):return "<structured value>"
    return f"<{type(value).__name__}>"


def planning_policy_text() -> str:
    return ("POLÍTICA_DE_PLANIFICACIÓN_0_0_2: identifier técnico de agente debe cumplir "
        f"{AGENT_IDENTIFIER_JSON_PATTERN}, longitud 1..{AGENT_IDENTIFIER_MAX_LENGTH}; ejemplos válidos "
        "graphics, game-engine, build-tools, qa2, a; inválidos game_engine, GameEngine, 2graphics, "
        "graphics-, -graphics, 'game engine', ../graphics, gráficos. El nombre visible admite Unicode. "
        "main es reservado; reutiliza agentes existentes y conserva referencias exactas y coherentes. "
        "Cada tarea de desarrollo debe esperar un cambio Git legítimo, commit, rama y PR. Integra las "
        "verificaciones en acceptance de la tarea que produce el cambio. No propongas verificaciones puras "
        "independientes, commits vacíos, PR ficticios ni cambios artificiales. Una tarea que añade pruebas, "
        "documentación o herramientas sí es válida si produce cambios legítimos. Los planes exclusivamente "
        "administrativos pueden tener agent_operations y cero tasks.")


def plan_output_schema() -> dict[str, Any]:
    identifier={"type":"string","minLength":AGENT_IDENTIFIER_MIN_LENGTH,
        "maxLength":AGENT_IDENTIFIER_MAX_LENGTH,"pattern":AGENT_IDENTIFIER_JSON_PATTERN}
    text={"type":"string","minLength":1,"maxLength":16384}
    string_list={"type":"array","maxItems":256,"items":text}
    definition={"identifier":identifier,"name":text,"role":text,
        "responsibilities":string_list,"exclusions":string_list,"justification":text}
    operation={"oneOf":[
        {"type":"object","additionalProperties":False,
         "required":["operation",*definition],
         "properties":{"operation":{"const":"create"},**definition}},
        {"type":"object","additionalProperties":False,
         "required":["operation","identifier","expected_revision","name","role","responsibilities","exclusions","justification"],
         "properties":{"operation":{"const":"update"},**definition,
             "expected_revision":{"type":"integer","minimum":1}}},
        {"type":"object","additionalProperties":False,
         "required":["operation","identifier","expected_revision","justification"],
         "properties":{"operation":{"enum":["archive","reactivate"]},"identifier":identifier,
             "expected_revision":{"type":"integer","minimum":1},"justification":text}}]}
    task={"type":"object","additionalProperties":False,
        "required":["id","title","description","agent","dependencies","acceptance"],
        "properties":{"id":{"type":"string","minLength":1,"maxLength":TASK_ID_LIMIT},
            "title":text,"description":text,"agent":identifier,
            "dependencies":string_list,"acceptance":string_list}}
    return {"type":"object","additionalProperties":False,
        "required":["version","objective","description","architecture_decisions","agent_operations","tasks"],
        "properties":{"version":{"const":CONTRACT_VERSION},"objective":text,
            "description":{"type":"string","maxLength":16384},
            "architecture_decisions":string_list,
            "agent_operations":{"type":"array","maxItems":256,"items":operation},
            "tasks":{"type":"array","maxItems":256,"items":task}}}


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
            raise PlanValidationError("INVALID_PLAN_CONTRACT","$","plan_contract",
                "El resultado no contiene exactamente las claves del contrato v2.",value)
        if value["version"] != CONTRACT_VERSION:
            raise PlanValidationError("INVALID_PLAN_CONTRACT","version","contract_version",
                "La versión del contrato de plan no está soportada.",value["version"])
        objective = self._text(value["objective"], "objective")
        description = self._text(value["description"], "description", allow_empty=True)
        decisions = self._strings(value["architecture_decisions"], "architecture_decisions")
        if not isinstance(value["agent_operations"], list) or not isinstance(value["tasks"], list):
            raise PlanValidationError("INVALID_PLAN_CONTRACT","agent_operations|tasks","array",
                "Las operaciones y tareas deben ser listas.")
        if not value["agent_operations"] and not value["tasks"]:
            raise PlanValidationError("INVALID_PLAN_CONTRACT","$","nonempty_plan",
                "Un plan ejecutable no puede estar vacío.")

        current = {a.identifier: a for a in self.agents.list(project_id)}
        projected = {k: {"agent": a, "status": a.status, "revision": a.current_revision}
                     for k, a in current.items()}
        operations: list[AgentOperation] = []
        operated: set[str] = set()
        canonical_ops: list[dict[str, Any]] = []
        for index,raw in enumerate(value["agent_operations"]):
            op = self._operation(raw, current, projected, operated,index)
            operations.append(op)
            canonical_ops.append(dict(op.payload))

        tasks: list[PlannedTask] = []
        names: set[str] = set()
        canonical_tasks: list[dict[str, Any]] = []
        for index,raw in enumerate(value["tasks"]):
            if not isinstance(raw, dict) or set(raw) != {"id","title","description","agent","dependencies","acceptance"}:
                raise PlanValidationError("INVALID_PLAN_CONTRACT",f"tasks[{index}]","task_contract",
                    "La tarea no cumple el contrato estructural.",raw)
            logical = str(raw["id"]).casefold()
            if not logical or len(logical) > TASK_ID_LIMIT or not logical[0].isalpha() or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in logical):
                raise PlanValidationError("INVALID_TASK_IDENTIFIER",f"tasks[{index}].id","task_identifier",
                    "El identificador local de tarea es inválido.",raw["id"])
            if logical in names:
                raise PlanValidationError("DUPLICATE_TASK_IDENTIFIER",f"tasks[{index}].id","unique_task_identifier",
                    "El identificador local de tarea está duplicado.",raw["id"])
            try:agent_id = validate_identifier(str(raw["agent"]))
            except ValidationError as exc:
                raise PlanValidationError("INVALID_AGENT_IDENTIFIER",f"tasks[{index}].agent","agent_identifier",
                    "La referencia de agente no cumple la gramática autoritativa.",raw["agent"]) from exc
            state = projected.get(agent_id)
            if state is None:
                raise PlanValidationError("UNKNOWN_AGENT_REFERENCE",f"tasks[{index}].agent","projected_agent_catalog",
                    "La tarea referencia un agente inexistente en el catálogo proyectado.",agent_id)
            if state["status"] is not AgentStatus.ACTIVE:
                raise PlanValidationError("ARCHIVED_AGENT_ASSIGNMENT",f"tasks[{index}].agent","active_agent",
                    "La tarea referencia un agente que no estará ACTIVE.",agent_id)
            dependencies = tuple(str(x).casefold() for x in self._strings(raw["dependencies"], "dependencies"))
            acceptance = tuple(self._strings(raw["acceptance"], "acceptance"))
            task = PlannedTask(logical, self._text(raw["title"], "title"),
                               self._text(raw["description"], "description"), agent_id,
                               dependencies, acceptance)
            names.add(logical); tasks.append(task)
            canonical_tasks.append({"id": logical, "title": task.title, "description": task.description,
                                    "agent": agent_id, "dependencies": list(dependencies),
                                    "acceptance": list(acceptance)})
        for index,task in enumerate(tasks):
            for dep_index,dependency in enumerate(task.dependencies):
                if dependency not in names:
                    raise PlanValidationError("INVALID_TASK_DEPENDENCY",
                        f"tasks[{index}].dependencies[{dep_index}]","existing_task",
                        "La dependencia referencia una tarea inexistente.",dependency)
        by = {task.logical_id: task for task in tasks}; visiting: set[str] = set(); done: set[str] = set()
        def visit(name: str) -> None:
            if name in visiting: raise PlanValidationError("CYCLIC_TASK_DEPENDENCY","tasks","acyclic_dag",
                "El DAG de tareas contiene un ciclo.",name)
            if name in done: return
            visiting.add(name)
            for dependency in by[name].dependencies: visit(dependency)
            visiting.remove(name); done.add(name)
        for name in sorted(names): visit(name)
        canonical = {"version": CONTRACT_VERSION, "objective": objective, "description": description,
                     "architecture_decisions": decisions, "agent_operations": canonical_ops,
                     "tasks": canonical_tasks}
        return ValidatedPlan(canonical, tuple(operations), tuple(tasks))

    def _operation(self, raw: Any, current: Mapping[str, Any], projected: dict[str, dict[str, Any]], operated: set[str], index: int) -> AgentOperation:
        if not isinstance(raw, dict) or raw.get("operation") not in {"create","update","archive","reactivate"}:
            raise PlanValidationError("INVALID_AGENT_OPERATION",f"agent_operations[{index}]","agent_operation",
                "La operación de agente es desconocida.",raw)
        operation = str(raw["operation"])
        try:identifier = validate_identifier(str(raw.get("identifier", "")))
        except ValidationError as exc:
            raise PlanValidationError("INVALID_AGENT_IDENTIFIER",f"agent_operations[{index}].identifier",
                "agent_identifier","El identificador contiene caracteres o longitud no permitidos.",
                raw.get("identifier")) from exc
        if identifier in operated:
            raise PlanValidationError("DUPLICATE_AGENT_IDENTIFIER",f"agent_operations[{index}].identifier",
                "one_operation_per_agent","El plan repite una operación para el mismo agente.",identifier)
        operated.add(identifier)
        definition_keys = {"operation","identifier","expected_revision","name","role","responsibilities","exclusions","justification"}
        lifecycle_keys = {"operation","identifier","expected_revision","justification"}
        expected: int | None = None
        if operation == "create":
            expected_keys = definition_keys - {"expected_revision"}
            if set(raw) != expected_keys or identifier == "main" or identifier in current:
                raise PlanValidationError("INVALID_AGENT_OPERATION",f"agent_operations[{index}]","create_specialist",
                    "La creación de especialista es incompatible con el catálogo.",identifier)
            self._definition(raw)
            projected[identifier] = {"agent": None, "status": AgentStatus.ACTIVE, "revision": 1}
        else:
            if set(raw) != (definition_keys if operation == "update" else lifecycle_keys):
                raise PlanValidationError("INVALID_AGENT_OPERATION",f"agent_operations[{index}]","operation_contract",
                    "La operación de agente no contiene exactamente los campos requeridos.",raw)
            agent = current.get(identifier)
            if agent is None: raise PlanValidationError("UNKNOWN_AGENT_REFERENCE",f"agent_operations[{index}].identifier",
                "existing_agent","La operación referencia un agente inexistente.",identifier)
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
