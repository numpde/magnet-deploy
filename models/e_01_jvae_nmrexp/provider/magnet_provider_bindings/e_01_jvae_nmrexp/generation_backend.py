"""Define the E01-owned generation port and its terminal vocabulary."""

from __future__ import annotations

from enum import Enum
from typing import Protocol, cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)


class E01GenerationOutcome(Enum):
    SUCCEEDED = "succeeded"
    REQUEST_REJECTED = "request_rejected"
    EXECUTION_FAILED = "execution_failed"


class E01GenerationIndeterminate(RuntimeError):
    """Generation may have been acquired but has no exact terminal result."""

    def __init__(self) -> None:
        super().__init__("E01 generation has no exact terminal result")


class E01GenerationBackend(Protocol):
    async def ensure_ready(self) -> None: ...

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> tuple[E01GenerationOutcome, dict[str, JsonValue]]: ...

    async def aclose(self) -> None: ...


def require_e01_generation_backend(
    value: object,
) -> E01GenerationBackend:
    """Return the exact backend after validating its semantic ports."""

    for port in ("ensure_ready", "generate", "aclose"):
        if not callable(getattr(value, port, None)):
            raise TypeError(f"E01 generation backend {port} must be callable")
    return cast(E01GenerationBackend, value)
