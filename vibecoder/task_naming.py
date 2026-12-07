"""Deterministic public identities for materialized M07 tasks."""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Mapping, Sequence

from .markdown import bullets, string_list

_PREFIX = re.compile(r"^(?:issue\d+-t\d+|task\s+[^:]+)\s*:\s*", re.IGNORECASE)
_BRANCH = re.compile(r"vibecoder/issue[1-9][0-9]*-p[1-9][0-9]*-t[1-9][0-9]*\Z")
MAX_PR_TITLE = 256
METADATA_MARKER = "vibecoder-task-metadata:v1"


def _positive(value: int, field: str) -> int:
    number = int(value)
    if number <= 0:
        raise ValueError(f"{field} debe ser positivo")
    return number


def task_reference(issue_number: int, task_number: int) -> str:
    return f"issue{_positive(issue_number, 'issue')}-t{_positive(task_number, 'task')}"


def plan_reference(issue_number: int, plan_number: int) -> str:
    return f"issue{_positive(issue_number, 'issue')}-p{_positive(plan_number, 'plan')}"


def canonical_branch(issue_number: int, plan_number: int, task_number: int) -> str:
    value = f"vibecoder/issue{_positive(issue_number, 'issue')}-p{_positive(plan_number, 'plan')}-t{_positive(task_number, 'task')}"
    if not _BRANCH.fullmatch(value):
        raise ValueError("referencia Git de tarea no válida")
    return value


def normalize_title_description(value: str) -> str:
    # Control characters never belong in GitHub titles. Whitespace, including
    # newlines, is normalized without translating or otherwise rewriting text.
    cleaned = "".join(" " if unicodedata.category(char).startswith("C") else char for char in str(value))
    cleaned = " ".join(cleaned.split())
    cleaned = _PREFIX.sub("", cleaned).strip()
    return cleaned or "Implement approved task"


def canonical_pr_title(issue_number: int, task_number: int, description: str) -> str:
    prefix = task_reference(issue_number, task_number) + ": "
    normalized = normalize_title_description(description)
    available = MAX_PR_TITLE - len(prefix)
    if available <= 0:
        raise ValueError("prefijo de Pull Request demasiado largo")
    return prefix + normalized[:available].rstrip()


def metadata_marker(task_id: str) -> str:
    return f"<!-- {METADATA_MARKER}:{task_id} -->"


def pull_request_body(*, task: Mapping[str, Any], dependencies: Sequence[str],
                      attempt: Mapping[str, Any]) -> str:
    metadata = {
        "version": 1,
        "project_id": str(task["project_id"]),
        "repository": str(task["canonical_name"]),
        "issue": int(task["issue_number"]),
        "plan_id": str(task["plan_id"]),
        "plan_number": int(task["plan_number"]),
        "plan_revision_id": str(task["plan_revision_id"]),
        "plan_revision": int(task["plan_revision"]),
        "plan_digest": str(task["plan_digest"]),
        "task_id": str(task["id"]),
        "task_number": int(task["visible_number"]),
        "task_ref": str(task["visible_ref"]),
        "proposed_task_id": str(task["logical_id"]),
        "agent": str(task["agent_identifier"]),
        "agent_id": str(task["agent_id"]),
        "agent_revision": int(task["agent_revision"]),
        "dependencies": list(dependencies),
        "branch": str(task["canonical_branch"]),
        "base_branch": str(task["base_branch"]),
        "base_sha": str(attempt["base_sha"]),
        "publication_attempt_id": str(attempt["id"]),
        "publication_attempt_number": int(attempt["attempt_number"]),
    }
    encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    acceptance=string_list(str(task["acceptance_json"]),field="acceptance_json")
    return "\n".join((
        f"Closes #{int(task['issue_number'])}", "",
        "## Trabajo aprobado", "",
        "### Objetivo", "",str(task["description"]),"",
        "### Criterios de aceptación", "",bullets(acceptance,empty="Ninguno."),"",
        "### Dependencias", "",bullets(tuple(f"`{item}`" for item in dependencies),empty="Ninguna."),"",
        "Revisión y merge: exclusivamente humanos.", "",
        "## Trazabilidad", "", "```json", encoded, "```", "",
        metadata_marker(str(task["id"])),
    ))


def has_task_marker(body: str, task_id: str) -> bool:
    return metadata_marker(task_id) in str(body or "")
