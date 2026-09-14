"""Define the semantic contract between lifecycle control and Server A adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from magnet_provider._nmr_api_failures import FailureInterpretation
from typing import cast, Protocol, TypeAlias

from magnet_provider.attempt_outcome import (
    PreparedAttemptComplete,
    PreparedAttemptFail,
)
from magnet_provider.attempt_progress import PreparedAttemptProgress
from magnet_provider.attempt_start import PreparedAttemptStart


class ProviderProtocolContractError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider protocol contract rejected: {reason}")


class ProviderProtocolFailureReason(Enum):
    INVALID_SUCCESS_ENVELOPE = "invalid_success_envelope"
    UNEXPECTED_RESPONSE = "unexpected_response"
    BAD_REQUEST = "bad_request"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORIZATION_DENIED = "authorization_denied"


class ExecutionAttemptCommitCertainty(Enum):
    PROVEN_NOT_COMMITTED = "proven_not_committed"
    COMMIT_POSSIBLE = "commit_possible"


@dataclass(frozen=True, slots=True)
class ProviderProtocolFailure:
    """A closed remote-response fact that makes this run unsafe to continue."""

    reason: ProviderProtocolFailureReason
    commit_certainty: ExecutionAttemptCommitCertainty
    problem: FailureInterpretation | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.reason) is not ProviderProtocolFailureReason:
            raise TypeError("reason must be a ProviderProtocolFailureReason")
        if type(self.commit_certainty) is not ExecutionAttemptCommitCertainty:
            raise TypeError(
                "commit_certainty must be an ExecutionAttemptCommitCertainty"
            )


@dataclass(frozen=True, slots=True)
class ProviderJobNotFound:
    """Server A authoritatively reports no provider-visible matching Job."""
    problem: FailureInterpretation | None = field(default=None, repr=False, compare=False)



@dataclass(frozen=True, slots=True)
class JobInputReadUnavailable:
    """No authoritative Job input-read outcome was available."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptUnavailable:
    commit_certainty: ExecutionAttemptCommitCertainty
    problem: FailureInterpretation | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.commit_certainty) is not ExecutionAttemptCommitCertainty:
            raise ProviderProtocolContractError(
                "execution_attempt_commit_certainty"
            )


@dataclass(frozen=True, slots=True)
class ExecutionAttemptNotFound:
    """Server A exposes no matching provider-visible execution attempt."""
    problem: FailureInterpretation | None = field(default=None, repr=False, compare=False)



@dataclass(frozen=True, slots=True)
class ExecutionAttemptReadUnavailable:
    """Server A supplied no authoritative lifecycle snapshot."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptConflict:
    """The requested attempt mutation conflicts with Server A's committed facts."""
    problem: FailureInterpretation | None = field(default=None, repr=False, compare=False)



TerminalDeliveryOutcome: TypeAlias = (
    bytes
    | ExecutionAttemptUnavailable
    | ExecutionAttemptNotFound
    | ExecutionAttemptConflict
    | ProviderProtocolFailure
)


class ProviderJobInputClient(Protocol):
    async def read_job_input(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> (
        bytes
        | ProviderJobNotFound
        | JobInputReadUnavailable
        | ProviderProtocolFailure
    ): ...

class ProviderAttemptStartClient(Protocol):
    async def start_attempt(
        self,
        command: PreparedAttemptStart,
        /,
    ) -> (
        bytes
        | ProviderJobNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ): ...

class ProviderAttemptReadClient(Protocol):
    async def read_execution_attempt(
        self,
        execution_attempt_ref: str,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptReadUnavailable
        | ProviderProtocolFailure
    ): ...

class ProviderAttemptProgressClient(Protocol):
    async def report_attempt_progress(
        self,
        command: PreparedAttemptProgress,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ):
        """Deliver one immutable observational command once."""

        ...

class ProviderTerminalMutationClient(Protocol):
    async def complete_attempt(
        self,
        command: PreparedAttemptComplete,
        /,
    ) -> TerminalDeliveryOutcome: ...

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> TerminalDeliveryOutcome: ...


class ProviderProtocolClient(
    ProviderJobInputClient,
    ProviderAttemptStartClient,
    ProviderAttemptReadClient,
    ProviderAttemptProgressClient,
    ProviderTerminalMutationClient,
    Protocol,
):
    """Complete Server A port required by one selected-Job lifecycle."""


def _require_ports(value: object, ports: tuple[str, ...]) -> object:
    if any(not callable(getattr(value, port, None)) for port in ports):
        raise TypeError("provider protocol client ports are invalid")
    return value


def require_provider_job_input_client(
    value: object,
    /,
) -> ProviderJobInputClient:
    return cast(
        ProviderJobInputClient,
        _require_ports(value, ("read_job_input",)),
    )


def require_provider_attempt_start_client(
    value: object,
    /,
) -> ProviderAttemptStartClient:
    return cast(
        ProviderAttemptStartClient,
        _require_ports(value, ("start_attempt",)),
    )


def require_provider_attempt_read_client(
    value: object,
    /,
) -> ProviderAttemptReadClient:
    return cast(
        ProviderAttemptReadClient,
        _require_ports(value, ("read_execution_attempt",)),
    )


def require_provider_attempt_progress_client(
    value: object,
    /,
) -> ProviderAttemptProgressClient:
    return cast(
        ProviderAttemptProgressClient,
        _require_ports(value, ("report_attempt_progress",)),
    )


def require_provider_terminal_mutation_client(
    value: object,
    /,
) -> ProviderTerminalMutationClient:
    return cast(
        ProviderTerminalMutationClient,
        _require_ports(value, ("complete_attempt", "fail_attempt")),
    )


def require_provider_protocol_client(
    value: object,
    /,
) -> ProviderProtocolClient:
    require_provider_job_input_client(value)
    require_provider_attempt_start_client(value)
    require_provider_attempt_read_client(value)
    require_provider_attempt_progress_client(value)
    require_provider_terminal_mutation_client(value)
    return cast(ProviderProtocolClient, value)
