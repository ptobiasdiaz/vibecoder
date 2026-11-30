"""Pure deterministic worker selection."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable

from .domain import PluginCapability, Worker
from .errors import ConflictError


@dataclass(frozen=True)
class WorkerSelection:
    worker: Worker


def select_worker(workers: Iterable[Worker], *,
                  required_capabilities: frozenset[PluginCapability] = frozenset()) -> WorkerSelection:
    """Select by operational fitness only.

    Native-session placement is deliberately absent: continuity is evaluated
    after the scheduler has selected a compatible worker.
    """
    available = list(workers)
    available = [w for w in available if w.usable and required_capabilities <= w.verified_capabilities]
    if not available:
        raise ConflictError("ningún worker compatible y utilizable")
    available.sort(key=lambda w: (
        w.active_executions / w.concurrency_limit,
        w.name.casefold(), w.id,
    ))
    return WorkerSelection(available[0])
