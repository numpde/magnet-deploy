"""Own the loaded destination policy for typed provider events."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
from types import MappingProxyType
from typing import Self

from magnet_provider.provider_events import (
    EventDestination,
    ProviderEvent,
    provider_event_types,
)


_LOGGER = logging.getLogger(__name__)
_PROVIDER_EVENT_TYPES = frozenset(provider_event_types())


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEventLogging:
    """Emit one reviewed event through one loaded policy snapshot.

    Event classes own identity, default severity, fact selection, ordering, and
    rendering. This snapshot owns only exact-type destination overrides. A
    producer loads it once for the larger observation and passes typed events to
    ``emit``; it never chooses a logging method or supplies pre-rendered text.
    """

    _overrides: Mapping[type[ProviderEvent], EventDestination] = field(
        default_factory=dict,
        repr=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self._overrides, Mapping):
            raise TypeError("provider event overrides must be a mapping")
        overrides: dict[type[ProviderEvent], EventDestination] = {}
        for event_type, destination in self._overrides.items():
            if event_type not in _PROVIDER_EVENT_TYPES:
                raise TypeError("provider event override type is not in the catalogue")
            if type(destination) is not EventDestination:
                raise TypeError("provider event override destination is invalid")
            overrides[event_type] = destination
        object.__setattr__(self, "_overrides", MappingProxyType(overrides))

    @classmethod
    def load(cls) -> Self:
        """Load one code-owned operational policy snapshot without I/O."""

        return cls()

    @classmethod
    def with_overrides(
        cls,
        overrides: Mapping[type[ProviderEvent], EventDestination],
        /,
    ) -> Self:
        """Construct an explicit snapshot for policy tests or future loaders."""

        return cls(_overrides=overrides)

    def emit(self, event: ProviderEvent, /) -> None:
        """Render and route one exact catalogue event."""

        event_type = type(event)
        if event_type not in _PROVIDER_EVENT_TYPES:
            raise TypeError("event must be an exact centralized provider event")
        destination = self._overrides.get(
            event_type,
            event.default_destination,
        )
        getattr(_LOGGER, destination.value)("%s", event.render())
