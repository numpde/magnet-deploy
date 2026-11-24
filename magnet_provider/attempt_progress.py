"""Expose advisory scientific progress phases and reviewed condition vocabulary."""

from enum import Enum
from typing import TypeGuard

from provider_core.adapters.nmr.v1.attempt_request import progress_body


def is_attempt_progress_condition_code(value: object) -> TypeGuard[str]:
    """Admit a non-null condition using the shared API vocabulary."""

    if value is None:
        return False
    try:
        progress_body("preparing", value)
    except (TypeError, ValueError):
        return False
    return True


class AttemptProgressPhase(Enum):
    """Coarse observations; ``running`` means analysis invocation is imminent.

    It does not prove that execution began.
    """

    PREPARING = "preparing"
    RUNNING = "running"
