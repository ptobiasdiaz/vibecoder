"""Pure Markdown presentation helpers for typed, already-authorized values."""
from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Mapping


def string_list(value: str, *, field: str) -> tuple[str, ...]:
    """Decode a known persisted JSON-list contract, never arbitrary user text."""
    try:decoded=json.loads(str(value))
    except (TypeError,json.JSONDecodeError) as exc:raise ValueError(f"{field} no contiene una lista JSON válida") from exc
    if not isinstance(decoded,list) or any(not isinstance(item,str) for item in decoded):
        raise ValueError(f"{field} no contiene una lista de texto")
    return tuple(decoded)


def bullets(values: Sequence[str], *, indent: str = "", empty: str | None = None) -> str:
    """Render bullets without interpreting escapes or otherwise rewriting markup."""
    items=[]
    for value in values:
        lines=str(value).replace("\r\n","\n").replace("\r","\n").split("\n")
        items.append(indent+"- "+lines[0]);items.extend(indent+"  "+line for line in lines[1:])
    if items:return "\n".join(items)
    return (indent+empty) if empty is not None else ""


def render_plan(*, data: Mapping[str, Any], revision: int, digest: str,
                plan_id: str, marker_prefix: str) -> str:
    lines=["**vibecoder · main**","",f"## Plan vibecoder — revisión {int(revision)}","",
        f"Hash: `{digest}`","","### Objetivo","",str(data["objective"])]
    description=str(data.get("description") or "")
    if description:lines += ["","### Descripción","",description]
    decisions=tuple(str(item) for item in data.get("architecture_decisions") or ())
    if decisions:lines += ["","### Decisiones arquitectónicas","",bullets(decisions)]
    operations=data.get("agent_operations") or ()
    if operations:
        lines += ["","### Cambios permanentes de agentes"]
        for operation in operations:
            identifier=str(operation["identifier"]);kind=str(operation["operation"])
            revision_text=(f" · revisión esperada {int(operation['expected_revision'])}"
                           if operation.get("expected_revision") is not None else "")
            lines += ["",f"#### `{identifier}`","",f"- Operación: `{kind}`{revision_text}"]
            if operation.get("name") is not None:lines += ["", "**Nombre**", "", str(operation["name"])]
            if operation.get("role") is not None:lines += ["", "**Rol**", "", str(operation["role"])]
            if operation.get("responsibilities") is not None:
                lines += ["", "**Responsabilidades**", "",bullets(tuple(str(x) for x in operation["responsibilities"]),empty="Ninguna.")]
            if operation.get("exclusions") is not None:
                lines += ["", "**Exclusiones**", "",bullets(tuple(str(x) for x in operation["exclusions"]),empty="Ninguna.")]
            lines += ["", "**Justificación**", "", str(operation["justification"])]
    tasks=data.get("tasks") or ()
    if tasks:
        lines += ["","### Tareas y asignaciones"]
        for task in tasks:
            lines += ["",f"#### `{task['id']}`","", "**Título**", "",str(task["title"]),
                "",f"- Agente: `{task['agent']}`","","**Descripción**","",str(task["description"]),
                "","**Dependencias**","",bullets(tuple(f"`{item}`" for item in task["dependencies"]),empty="Ninguna."),
                "","**Criterios de aceptación**","",bullets(tuple(str(item) for item in task["acceptance"]),empty="Ninguno.")]
    lines += ["","Si confirmas este plan, añade la etiqueta `vibecoder:approve` a esta Issue.","",f"{marker_prefix}{plan_id} -->"]
    return "\n".join(lines)
