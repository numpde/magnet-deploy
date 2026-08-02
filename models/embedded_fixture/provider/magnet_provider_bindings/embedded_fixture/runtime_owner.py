"""Own the runnerless fixture's resource-free activation lifetime."""

from __future__ import annotations

from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
)
from magnet_provider_bindings.embedded_fixture.processor import (
    EmbeddedFixtureProcessor,
)


class EmbeddedFixtureRuntime:
    __slots__ = ("_activation_available",)

    def __init__(self) -> None:
        self._activation_available = True

    def activate(
        self,
        config: EmbeddedFixtureBindingConfig,
    ) -> EmbeddedFixtureProcessor:
        if not self._activation_available:
            raise RuntimeError("embedded fixture runtime cannot activate again")
        self._activation_available = False
        return EmbeddedFixtureProcessor(config)

    async def interrupt(self) -> None:
        self._activation_available = False

    async def aclose(self) -> None:
        self._activation_available = False
