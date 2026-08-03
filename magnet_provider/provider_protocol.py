"""Define the semantic contract between lifecycle control and Server A adapters."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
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


@dataclass(frozen=True, slots=True)
class JobInputReadUnavailable:
    """No authoritative Job input-read outcome was available."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptUnavailable:
    commit_certainty: ExecutionAttemptCommitCertainty

    def __post_init__(self) -> None:
        if type(self.commit_certainty) is not ExecutionAttemptCommitCertainty:
            raise ProviderProtocolContractError(
                "execution_attempt_commit_certainty"
            )


@dataclass(frozen=True, slots=True)
class ExecutionAttemptNotFound:
    """Server A exposes no matching provider-visible execution attempt."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptReadUnavailable:
    """Server A supplied no authoritative lifecycle snapshot."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptConflict:
    """The requested attempt mutation conflicts with Server A's committed facts."""


TerminalDeliveryOutcome: TypeAlias = (
    bytes
    | ExecutionAttemptUnavailable
    | ExecutionAttemptNotFound
    | ExecutionAttemptConflict
    | ProviderProtocolFailure
)


class ProviderProtocolClient(Protocol):
    """Expose typed provider-API effects without transport-specific policy.

    Mutation methods preserve whether failed delivery was proven not committed
    or may have committed; lifecycle control cannot recover that fact from an
    undifferentiated exception.
    """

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


def require_provider_protocol_client(
    value: object,
    /,
) -> ProviderProtocolClient:
    for port in (
        "read_job_input",
        "start_attempt",
        "read_execution_attempt",
        "report_attempt_progress",
        "complete_attempt",
        "fail_attempt",
    ):
        if not callable(getattr(value, port, None)):
            raise TypeError("provider protocol client ports are invalid")
    return cast(ProviderProtocolClient, value)
