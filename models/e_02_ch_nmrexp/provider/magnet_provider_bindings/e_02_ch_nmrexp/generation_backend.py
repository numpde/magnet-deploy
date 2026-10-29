"""Define the implementation-owned generation port and terminal vocabulary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeAlias, cast

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

from provider_core.result_verbosity import ResultVerbosity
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
class GenerationSucceeded:
    canonical_result: bytes


@dataclass(frozen=True, slots=True)
class GenerationTooLarge:
    pass


GenerationResult: TypeAlias = (
    GenerationSucceeded
    | GenerationInputRejected
    | GenerationRequestRejected
    | GenerationExecutionFailed
    | GenerationTooLarge
)
GenerationInputValidation: TypeAlias = GenerationInputRejected | None


class GenerationBackend(Protocol):
    async def ensure_ready(self) -> None: ...

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
        report_condition,
    ) -> GenerationInputValidation: ...

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
        report_condition,
    ) -> GenerationResult: ...

    async def aclose(self) -> None: ...


def require_generation_backend(value: object, /) -> GenerationBackend:
    for name in ("ensure_ready", "validate_model_input", "generate", "aclose"):
        if not callable(getattr(value, name, None)):
            raise TypeError(f"generation backend {name} must be callable")
    return cast(GenerationBackend, value)
