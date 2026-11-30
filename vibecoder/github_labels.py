"""M07.6 canonical GitHub label catalogue and state projection."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


CATALOG_VERSION = 1


@dataclass(frozen=True)
class LabelDefinition:
    name: str
    color: str
    description: str
    kind: str


LABELS = (
    LabelDefinition("vibecoder:active", "5319E7", "Habilita la conversación con vibecoder", "ACTION_PERSISTENT"),
    LabelDefinition("vibecoder:approve", "0E8A16", "Aprueba la propuesta vigente", "ACTION_CONSUMABLE"),
    LabelDefinition("vibecoder:cancel", "B60205", "Cancela el plan vigente", "ACTION_CONSUMABLE"),
    LabelDefinition("vibecoder:planning", "1D76DB", "Elaboración de una propuesta", "STATE"),
    LabelDefinition("vibecoder:awaiting-approval", "FBCA04", "Esperando aprobación humana", "STATE"),
    LabelDefinition("vibecoder:queued", "BFD4F2", "Trabajo aprobado pendiente de ejecución", "STATE"),
    LabelDefinition("vibecoder:working", "0052CC", "Trabajo en ejecución", "STATE"),
    LabelDefinition("vibecoder:awaiting-merge", "FBCA04", "Esperando integración humana", "STATE"),
    LabelDefinition("vibecoder:waiting-retry", "F9D0C4", "Esperando un reintento", "STATE"),
    LabelDefinition("vibecoder:blocked", "D93F0B", "Trabajo bloqueado", "STATE"),
    LabelDefinition("vibecoder:failed", "B60205", "Fallo del plan o de su ejecución", "STATE"),
    LabelDefinition("vibecoder:cancelling", "D93F0B", "Cancelación en curso", "STATE"),
    LabelDefinition("vibecoder:cancelled", "6E7781", "Plan cancelado", "STATE"),
    LabelDefinition("vibecoder:completed", "0E8A16", "Plan completado", "STATE"),
)
BY_NAME = {item.name: item for item in LABELS}
STATE_LABELS = frozenset(item.name for item in LABELS if item.kind == "STATE")
ACTION_LABELS = frozenset(item.name for item in LABELS if item.kind.startswith("ACTION"))


def aggregate_plan_state(plan: Mapping[str, Any] | None, tasks: Sequence[Mapping[str, Any]],
                         pull_requests: Sequence[Mapping[str, Any]], *, has_unknown: bool = False,
                         planning: bool = False, published: bool = False) -> str | None:
    """Project durable operational state to exactly one managed state label."""
    if planning: return "vibecoder:planning"
    if not plan: return None
    state = str(plan.get("state") or "PROPOSED")
    if state == "CANCELLING": return "vibecoder:cancelling"
    if state == "CANCELLED": return "vibecoder:cancelled"
    if state == "COMPLETED": return "vibecoder:completed"
    if has_unknown or any(str(item.get("status")) in {"BLOCKED", "UNKNOWN"} for item in tasks):
        return "vibecoder:blocked"
    if state == "FAILED" or any(str(item.get("status")) == "FAILED" for item in tasks):
        return "vibecoder:failed"
    if state == "PROPOSED": return "vibecoder:awaiting-approval" if published else "vibecoder:planning"
    if any(str(item.get("status")) in {"RUNNING", "PREPARING"} for item in tasks): return "vibecoder:working"
    if any(str(item.get("status")) == "WAITING_RETRY" for item in tasks): return "vibecoder:waiting-retry"
    if tasks and all(str(item.get("status")) in {"COMPLETED", "MERGED", "CANCELLED"} for item in tasks):
        if pull_requests and not all(str(item.get("status")) == "MERGED" for item in pull_requests):
            return "vibecoder:awaiting-merge"
        return "vibecoder:completed"
    if not tasks and state == "MATERIALIZED": return "vibecoder:completed"
    return "vibecoder:queued"
