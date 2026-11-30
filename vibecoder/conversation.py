"""M07.5 natural-conversation contracts and safe presentation helpers."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping

from .agent_service import AgentService, validate_identifier
from .domain import AgentStatus
from .errors import ConflictError, ValidationError
from .history import HistoryRedactor
from .sqlite import SQLiteRepository

INTERPRETATION_VERSION = 1
INTENTS = frozenset({"ANSWER", "DELEGATE", "PLAN", "REVISE_PLAN", "CLARIFY"})
MAX_RESPONSE = 60_000


@dataclass(frozen=True)
class Interpretation:
    intent: str
    payload: Mapping[str, Any]


class ConversationContract:
    """Strictly validate model decisions; language is never parsed in the daemon."""

    def __init__(self, repository: SQLiteRepository):
        self.repository = repository
        self.agents = AgentService(repository)

    def validate(self, project_id: str, value: Any) -> Interpretation:
        if not isinstance(value, dict) or value.get("version") != INTERPRETATION_VERSION:
            raise ValidationError("contrato conversacional no soportado")
        intent = value.get("intent")
        if intent not in INTENTS: raise ValidationError("intención conversacional no soportada")
        keys = {
            "ANSWER": {"version","intent","response"},
            "CLARIFY": {"version","intent","response"},
            "DELEGATE": {"version","intent","agent","question","reason"},
            "PLAN": {"version","intent","plan"},
            "REVISE_PLAN": {"version","intent","target_revision","reason","plan"},
        }[str(intent)]
        if set(value) != keys: raise ValidationError("campos conversacionales desconocidos o ausentes")
        if intent in {"ANSWER","CLARIFY"}:
            self._text(value["response"], "response")
        elif intent == "DELEGATE":
            identifier=validate_identifier(str(value["agent"]));agent=self.agents.get_by_identifier(project_id,identifier)
            if agent.status is not AgentStatus.ACTIVE: raise ConflictError("el agente delegado no está ACTIVE")
            if identifier == "main": raise ValidationError("una delegación debe dirigirse a un especialista")
            self._text(value["question"],"question");self._text(value["reason"],"reason")
        elif intent == "PLAN":
            if not isinstance(value["plan"],dict):raise ValidationError("plan conversacional inválido")
        else:
            if not isinstance(value["target_revision"],int) or value["target_revision"]<1:raise ValidationError("revisión objetivo inválida")
            self._text(value["reason"],"reason")
            if not isinstance(value["plan"],dict):raise ValidationError("revisión de plan inválida")
        return Interpretation(str(intent), dict(value))

    @staticmethod
    def _text(value: Any, name: str) -> str:
        if not isinstance(value,str) or not value.strip() or len(value.encode("utf-8"))>MAX_RESPONSE:
            raise ValidationError(f"{name} inválido")
        return value


def safe_response(identifier: str, body: str) -> tuple[str, str, int]:
    """Redact before persistence/publication and add deterministic logical authorship."""
    validate_identifier(identifier)
    clean=HistoryRedactor().redact(body)
    text=str(clean.value)
    if len(text.encode("utf-8"))>MAX_RESPONSE:raise ValidationError("respuesta demasiado extensa para GitHub")
    signed=f"**vibecoder · {identifier}**\n\n{text}"
    return signed, hashlib.sha256(signed.encode()).hexdigest(), clean.count
