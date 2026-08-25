"""Define the implementation-owned generation port and terminal vocabulary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeAlias, cast

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider.text_provenance import ProviderDiagnosticText


@dataclass(frozen=True, slots=True)
class GenerationRequestRejected:
    diagnostic: ProviderDiagnosticText


@dataclass(frozen=True, slots=True)
class GenerationExecutionFailed:
    diagnostic: ProviderDiagnosticText


@dataclass(frozen=True, slots=True)
class GenerationInputRejected:
    """The loaded model rejected an input with safe correction evidence."""

    diagnostic: ProviderDiagnosticText


class GenerationUnavailable(RuntimeError):
    """The backend could not establish readiness within its bounded policy."""

    def __init__(self) -> None:
        super().__init__("generation backend is unavailable")


class GenerationIndeterminate(RuntimeError):
    """Generation may have been acquired but has no exact terminal result."""

    def __init__(self) -> None:
        super().__init__("generation has no exact terminal result")


@dataclass(frozen=True, slots=True)
class GeneratedCandidate:
    """One likelihood-ranked candidate projected by the runner."""

    smiles: str

    def __post_init__(self) -> None:
        if type(self.smiles) is not str:
            raise TypeError("candidate smiles must be exact text")


@dataclass(frozen=True, slots=True, kw_only=True)
class GenerationSucceeded:
    candidates: tuple[GeneratedCandidate, ...]
    decode: dict[str, JsonValue]
    model_input: dict[str, JsonValue]
    seed: int

    def __post_init__(self) -> None:
        if type(self.candidates) is not tuple or not self.candidates:
            raise TypeError("generation candidates must be a non-empty tuple")
        if any(
            type(candidate) is not GeneratedCandidate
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
            raise ValueError("generation seed must be non-negative")


GenerationResult: TypeAlias = (
    GenerationSucceeded
    | GenerationInputRejected
    | GenerationRequestRejected
    | GenerationExecutionFailed
)
GenerationInputValidation: TypeAlias = GenerationInputRejected | None


class GenerationBackend(Protocol):
    async def ensure_ready(self) -> None: ...

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
    ) -> GenerationInputValidation: ...

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
    ) -> GenerationResult: ...

    async def aclose(self) -> None: ...


def require_generation_backend(value: object, /) -> GenerationBackend:
    for name in ("ensure_ready", "validate_model_input", "generate", "aclose"):
        if not callable(getattr(value, name, None)):
            raise TypeError(f"generation backend {name} must be callable")
    return cast(GenerationBackend, value)
