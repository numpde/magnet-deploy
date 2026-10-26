"""Expose advisory scientific progress phases and reviewed condition vocabulary."""

from enum import Enum
from typing import Protocol, TypeGuard

from provider_core.attempt_request import progress_body


def is_attempt_progress_condition_code(value: object) -> TypeGuard[str]:
    """Admit a non-null condition using the shared API vocabulary."""

    if value is None:
        return False
    try:
        progress_body("preparing", value)
    except ValueError:
        return False
    return True


class AttemptProgressPhase(Enum):
    """Coarse observations; ``running`` means analysis invocation is imminent.

    It does not prove that execution began.
    """

    PREPARING = "preparing"
    RUNNING = "running"


class AttemptProgressReporter(Protocol):
    """Observe progress separately from immutable input and terminal outcome."""

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        """Observe one defined phase without acquiring outcome ownership."""

        ...

    async def report_condition(self, condition_code: str | None, /) -> None:
        """Observe or clear one condition without acquiring outcome ownership."""

        ...
