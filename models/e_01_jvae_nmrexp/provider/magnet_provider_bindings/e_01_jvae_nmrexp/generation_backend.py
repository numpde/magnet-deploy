"""Define the E01-owned generation port and its terminal vocabulary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeAlias, cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)


@dataclass(frozen=True, slots=True)
class E01GenerationRejected:
    diagnostic: ProviderDiagnosticText


@dataclass(frozen=True, slots=True)
class E01GenerationFailed:
    diagnostic: ProviderDiagnosticText


@dataclass(frozen=True, slots=True)
class E01ModelInputRejected:
    diagnostic: ProviderDiagnosticText


class E01GenerationUnavailable(RuntimeError):
    """The backend could not establish readiness within its bounded policy."""

    def __init__(self) -> None:
        super().__init__("generation backend is unavailable")


class E01GenerationIndeterminate(RuntimeError):
    """Generation may have been acquired but has no exact terminal result."""

    def __init__(self) -> None:
        super().__init__("generation has no exact terminal result")


@dataclass(frozen=True, slots=True)
class E01GeneratedCandidate:
    text: str
    token_ids: tuple[int, ...] | None
    tokens: tuple[str, ...] | None

    def __post_init__(self) -> None:
        if type(self.text) is not str:
            raise TypeError("candidate text must be exact text")
        if self.token_ids is not None:
            if type(self.token_ids) is not tuple:
                raise TypeError("candidate token_ids must be a tuple or None")
            if not self.token_ids:
                raise ValueError("candidate token_ids must not be empty")
            if any(type(token_id) is not int for token_id in self.token_ids):
                raise TypeError("candidate token_ids must contain exact integers")
            if any(token_id < 0 for token_id in self.token_ids):
                raise ValueError("candidate token_ids must be non-negative integers")
        if self.tokens is not None and (
            type(self.tokens) is not tuple
            or any(type(token) is not str for token in self.tokens)
        ):
            raise TypeError("candidate tokens must be a tuple or None")
        if (
            self.token_ids is not None
            and self.tokens is not None
            and len(self.tokens) > len(self.token_ids)
        ):
            raise ValueError("candidate tokens must not outnumber token ids")
        if self.tokens is not None and self.text != "".join(self.tokens):
            raise ValueError("candidate text must equal its joined tokens")


@dataclass(frozen=True, slots=True, kw_only=True)
class E01GenerationSucceeded:
    candidates: tuple[E01GeneratedCandidate, ...]
    decode: dict[str, JsonValue]
    model_input: dict[str, JsonValue]
    seed: int

    def __post_init__(self) -> None:
        if type(self.candidates) is not tuple or not self.candidates:
            raise TypeError("generation candidates must be a non-empty tuple")
        if any(
            type(candidate) is not E01GeneratedCandidate
            for candidate in self.candidates
        ):
            raise TypeError("generation candidates contain an unexpected value")
        if type(self.decode) is not dict:
            raise TypeError("generation decode must be a dictionary")
        if type(self.model_input) is not dict:
            raise TypeError("generation model_input must be a dictionary")
        if type(self.seed) is not int:
            raise TypeError("generation seed must be an exact integer")
        if self.seed < 0:
            raise ValueError("generation seed must be a non-negative integer")


E01GenerationResult: TypeAlias = (
    E01GenerationSucceeded
    | E01ModelInputRejected
    | E01GenerationRejected
    | E01GenerationFailed
)
E01ModelInputValidation: TypeAlias = E01ModelInputRejected | None


class E01GenerationBackend(Protocol):
    async def ensure_ready(self) -> None: ...

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
    ) -> E01ModelInputValidation: ...

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> E01GenerationResult: ...

    async def aclose(self) -> None: ...


def require_e01_generation_backend(
    value: object,
) -> E01GenerationBackend:
    """Return the exact backend after validating its semantic ports."""

    for port in ("ensure_ready", "validate_model_input", "generate", "aclose"):
        if not callable(getattr(value, port, None)):
            raise TypeError(f"generation backend {port} must be callable")
    return cast(E01GenerationBackend, value)
