"""Canonical permanent-agent API.

The pre-M07 specialist manager was not part of the active M06 entry points and
depended on the retired account-bound domain.  It is intentionally not kept as
a compatibility API.
"""

from .agent_service import (
    AGENT_IDENTIFIER,
    MAIN_EXCLUSIONS,
    MAIN_NAME,
    MAIN_RESPONSIBILITIES,
    MAIN_ROLE,
    AgentService,
    instruction_path,
    validate_identifier,
    validate_instruction_path,
)

__all__ = [
    "AGENT_IDENTIFIER",
    "MAIN_EXCLUSIONS",
    "MAIN_NAME",
    "MAIN_RESPONSIBILITIES",
    "MAIN_ROLE",
    "AgentService",
    "instruction_path",
    "validate_identifier",
    "validate_instruction_path",
]
