"""Own the selected-Job run results returned by the lifecycle controller."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import TypeAlias, TypeGuard, get_args

import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.attempt_identity import is_bounded_provider_attempt_key
from magnet_provider.attempt_outcome import AttemptCompleteReceipt, AttemptFailReceipt
from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    StartDisposition,
    is_execution_attempt_ref,
)
from magnet_provider.protocol_values import is_sha256_fingerprint


_SAFE_RESPONSE_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)


class RunOutcomeError(ValueError):
    """A caller-constructed run outcome violates its local contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"run outcome rejected: {reason}")


@dataclass(frozen=True, slots=True)
class ExistingInProgress:
    """A replayed active Attempt represented by its bound API receipt.

    The selected-Job campaign yields this Attempt to continual reconciliation;
    ``started_at`` remains API evidence rather than local freshness policy.
    """

    start_receipt: AttemptStartReceipt

    def __post_init__(self) -> None:
        if type(self.start_receipt) is not AttemptStartReceipt:
            raise RunOutcomeError("start_receipt_type")
        if (
            self.start_receipt.disposition
            is not StartDisposition.REPLAYED_IN_PROGRESS
        ):
            raise RunOutcomeError("existing_in_progress_receipt")


@dataclass(frozen=True, slots=True)
class ExistingTerminal:
    start_receipt: AttemptStartReceipt

    def __post_init__(self) -> None:
        if type(self.start_receipt) is not AttemptStartReceipt:
            raise RunOutcomeError("start_receipt_type")
        if self.start_receipt.disposition not in {
            StartDisposition.REPLAYED_SUCCEEDED,
            StartDisposition.REPLAYED_FAILED,
            StartDisposition.REPLAYED_EXPIRED,
        }:
            raise RunOutcomeError("existing_terminal_receipt")


@dataclass(frozen=True, slots=True)
class SelectionNotAdmitted:
    """The selected Job falls outside this implementation's authority."""


@dataclass(frozen=True, slots=True)
class StaleSelection:
    """The selected Job disappeared before its Attempt could be admitted."""


@dataclass(frozen=True, slots=True)
class InputReadUnavailable:
    """Server A could not provide the selected Job input."""


@dataclass(frozen=True, slots=True)
class AnalysisProcessorUnavailable:
    """The processor could not become ready before attempt admission."""


@dataclass(frozen=True, slots=True)
class AttemptObservationGapExpired:
    """Attempt observation was unavailable beyond the configured bound."""


@dataclass(frozen=True, slots=True)
class JobCancelled:
    """Server A cancelled the Job and local analysis has reached a stop."""

    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


@dataclass(frozen=True, slots=True)
class AttemptExpired:
    """Server A expired the Attempt and local work has reached a stop."""

    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


@dataclass(frozen=True, slots=True)
class StartConflict:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class StartNotDelivered:
    """Attempt start was proven not committed and may be retried."""


@dataclass(frozen=True, slots=True)
class StartReconciliationNeeded:
    provider_attempt_key: str
    protocol_failure_reason: (
        _provider_protocol.ProviderProtocolFailureReason | None
    ) = None

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _validate_protocol_failure_reason(self.protocol_failure_reason)


class TerminalReconciliationReason(Enum):
    EXECUTION_ATTEMPT_NOT_FOUND = "execution_attempt_not_found"
    EXECUTION_ATTEMPT_CONFLICT = "execution_attempt_conflict"
    DELIVERY_PROVEN_NOT_COMMITTED = "delivery_proven_not_committed"
    DELIVERY_COMMIT_POSSIBLE = "delivery_commit_possible"


@dataclass(frozen=True, slots=True, kw_only=True)
class CompleteReconciliationNeeded:
    reason: TerminalReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    protocol_failure_reason: (
        _provider_protocol.ProviderProtocolFailureReason | None
    ) = None

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise RunOutcomeError("terminal_reconciliation_reason")
        _validate_terminal_protocol_failure_reason(
            self.reason,
            self.protocol_failure_reason,
        )
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailReconciliationNeeded:
    reason: TerminalReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    protocol_failure_reason: (
        _provider_protocol.ProviderProtocolFailureReason | None
    ) = None

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise RunOutcomeError("terminal_reconciliation_reason")
        _validate_terminal_protocol_failure_reason(
            self.reason,
            self.protocol_failure_reason,
        )
        _validate_terminal_evidence_fields(self)


TerminalReconciliationEvidence: TypeAlias = (
    CompleteReconciliationNeeded
    | FailReconciliationNeeded
)
_TERMINAL_RECONCILIATION_EVIDENCE_TYPES = get_args(
    TerminalReconciliationEvidence
)


def is_terminal_reconciliation_evidence(
    value: object,
    /,
) -> TypeGuard[TerminalReconciliationEvidence]:
    return type(value) in _TERMINAL_RECONCILIATION_EVIDENCE_TYPES


class AnalysisReconciliationReason(Enum):
    """Why a started attempt lacks an authoritative analysis decision."""

    INDETERMINATE = "analysis_indeterminate"
    PROGRESS_REPORTING_FAILURE = "progress_reporting_failure"
    PROCESSOR_EXCEPTION = "analysis_processor_exception"
    RESULT_SCHEMA_NOT_ALLOWED = "analysis_result_schema_not_allowed"
    RESULT_TOO_LARGE = "analysis_result_too_large"
    INVALID_OUTCOME_TYPE = "analysis_outcome_type"
    UNAVAILABILITY_ESCAPED_RETRY_BOUNDARY = (
        "analysis_unavailability_escaped_retry_boundary"
    )
    FAILURE_HELD = "analysis_failure_held"
    FAILURE_POLICY_DRIFT = "analysis_failure_policy_drift"
    ATTEMPT_OBSERVATION_FAILED = "attempt_observation_failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisReconciliationNeeded:
    reason: AnalysisReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        if type(self.reason) is not AnalysisReconciliationReason:
            raise RunOutcomeError("analysis_reconciliation_reason")
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


@dataclass(frozen=True, slots=True, kw_only=True)
class InvalidStartResponseEvidence:
    reason: str
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True, kw_only=True)
class DriftingStartResponseEvidence:
    reason: str
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True, kw_only=True)
class InvalidFailResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class InvalidCompleteResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class DriftingCompleteResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class DriftingFailResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_response_reason(self.reason)
        _validate_terminal_evidence_fields(self)


ReconciliationEvidence: TypeAlias = (
    StartReconciliationNeeded
    | AnalysisReconciliationNeeded
    | TerminalReconciliationEvidence
    | InvalidStartResponseEvidence
    | DriftingStartResponseEvidence
    | InvalidCompleteResponseEvidence
    | DriftingCompleteResponseEvidence
    | InvalidFailResponseEvidence
    | DriftingFailResponseEvidence
)
_RECONCILIATION_EVIDENCE_TYPES = get_args(ReconciliationEvidence)


def is_reconciliation_evidence(
    value: object,
    /,
) -> TypeGuard[ReconciliationEvidence]:
    return type(value) in _RECONCILIATION_EVIDENCE_TYPES


AuthoritativeTerminalOutcome: TypeAlias = (
    AttemptCompleteReceipt
    | AttemptFailReceipt
    | JobCancelled
    | AttemptExpired
)
_AUTHORITATIVE_TERMINAL_OUTCOME_TYPES = get_args(AuthoritativeTerminalOutcome)


def is_authoritative_terminal_outcome(
    value: object,
    /,
) -> TypeGuard[AuthoritativeTerminalOutcome]:
    return type(value) in _AUTHORITATIVE_TERMINAL_OUTCOME_TYPES


TerminalCommandOutcome: TypeAlias = (
    AuthoritativeTerminalOutcome
    | TerminalReconciliationEvidence
)


RunOneOutcome: TypeAlias = (
    AuthoritativeTerminalOutcome
    | ExistingInProgress
    | ExistingTerminal
    | SelectionNotAdmitted
    | StaleSelection
    | InputReadUnavailable
    | AnalysisProcessorUnavailable
    | AttemptObservationGapExpired
    | StartConflict
    | StartNotDelivered
    | StartReconciliationNeeded
    | TerminalReconciliationEvidence
    | AnalysisReconciliationNeeded
)


class FatalRunError(RuntimeError):
    """The run cannot safely continue; reconciliation may still be required."""

    def __init__(
        self,
        reason: str,
        *,
        reconciliation: ReconciliationEvidence | None = None,
    ) -> None:
        if type(reason) is not str or _SAFE_FAILURE_REASON.fullmatch(reason) is None:
            raise RunOutcomeError("fatal_reason")
        if reconciliation is not None and not is_reconciliation_evidence(
            reconciliation
        ):
            raise RunOutcomeError("fatal_reconciliation_type")
        self.reason = reason
        self.reconciliation = reconciliation
        super().__init__(f"run one stopped: {reason}")


def _validate_protocol_failure_reason(
    reason: _provider_protocol.ProviderProtocolFailureReason | None,
) -> None:
    if (
        reason is not None
        and type(reason) is not _provider_protocol.ProviderProtocolFailureReason
    ):
        raise RunOutcomeError("provider_protocol_failure_reason")


def _validate_terminal_protocol_failure_reason(
    reason: TerminalReconciliationReason,
    protocol_failure_reason: _provider_protocol.ProviderProtocolFailureReason | None,
) -> None:
    _validate_protocol_failure_reason(protocol_failure_reason)
    if (
        protocol_failure_reason is not None
        and reason
        not in {
            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        }
    ):
        raise RunOutcomeError("terminal_protocol_failure_reason")


def _validate_response_reason(reason: object) -> None:
    if type(reason) is not str or _SAFE_RESPONSE_REASON.fullmatch(reason) is None:
        raise RunOutcomeError("response_reconciliation_reason")


def _validate_terminal_evidence_fields(value: object) -> None:
    _require_attempt_key(value.provider_attempt_key)
    _require_execution_attempt_ref(value.execution_attempt_ref)
    if not is_sha256_fingerprint(value.terminal_command_sha256):
        raise RunOutcomeError("terminal_command_sha256")


def _require_attempt_key(value: object) -> None:
    if not is_bounded_provider_attempt_key(value):
        raise RunOutcomeError("provider_attempt_key")


def _require_execution_attempt_ref(value: object) -> None:
    if not is_execution_attempt_ref(value):
        raise RunOutcomeError("execution_attempt_ref")
