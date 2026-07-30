"""Own provider event disposition independently of event production."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Callable, Self


_LOGGER = logging.getLogger(__name__)


_EventLogger = Callable[[str], None]


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEventLogging:
    """Select how provider observations report operator events.

    Related records share one code-owned snapshot. ``load`` is currently pure;
    if policy later comes from a reloadable source, refresh and cache ownership
    belong outside event emission.
    """

    endpoint_non_success: _EventLogger = field(repr=False)
    api_problem_diagnostic: _EventLogger = field(repr=False)

    @classmethod
    def load(cls) -> Self:
        return cls(
            endpoint_non_success=cls._info,
            api_problem_diagnostic=cls._debug,
        )

    @staticmethod
    def _info(message: str) -> None:
        _LOGGER.info("%s", message)

    @staticmethod
    def _debug(message: str) -> None:
        _LOGGER.debug("%s", message)
