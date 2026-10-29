"""Define the E01-owned generation port and its terminal vocabulary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeAlias, cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import JsonValue
from magnet_provider.text_provenance import ProviderDiagnosticText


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
class E01GenerationSucceeded:
    canonical_result: bytes


@dataclass(frozen=True, slots=True)
class E01GenerationTooLarge:
    pass


E01GenerationResult: TypeAlias = (
    E01GenerationSucceeded
    | E01ModelInputRejected
    | E01GenerationRejected
    | E01GenerationFailed
    | E01GenerationTooLarge
)
E01ModelInputValidation: TypeAlias = E01ModelInputRejected | None


class E01GenerationBackend(Protocol):
    async def ensure_ready(self) -> None: ...

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
        report_condition,
    ) -> E01ModelInputValidation: ...

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
        report_condition,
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
