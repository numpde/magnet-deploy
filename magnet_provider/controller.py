"""Own one selected Job's provider-API lifecycle without model semantics.

The controller orders input read, Attempt start, concurrent cancellation
observation and analysis, and exact terminal retention before delivery. The
process root supplies pacing and health publication; the injected processor
supplies analysis-specific interpretation and execution.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
import logging
import math
import re
from typing import Protocol, TypeAlias

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_identity import (
    is_bounded_provider_attempt_key,
    provider_attempt_key,
)
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    AttemptOutcomeError,
    CompleteResponseDrift,
    FailResponseDrift,
    InvalidCompleteResponse,
    InvalidFailResponse,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    MAX_CANONICAL_RESULT_BYTES,
    require_result_schema_id,
    parse_attempt_complete_response,
    parse_attempt_fail_response,
    prepare_attempt_complete,
    prepare_attempt_fail,
    require_failure_code,
    require_failure_message,
)
from magnet_provider.attempt_read import (
    AttemptReadResponseDrift,
    AttemptSnapshot,
    InvalidAttemptReadResponse,
    parse_attempt_read_response,
)
from magnet_provider.attempt_progress import (
    AttemptProgressError,
    AttemptProgressPhase,
    AttemptProgressReporter,
    InvalidProgressResponse,
    PreparedAttemptProgress,
    ProgressResponseDrift,
    is_attempt_progress_condition_code,
    parse_attempt_progress_response,
    prepare_attempt_progress,
)
from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    InvalidStartResponse,
    PreparedAttemptStart,
    StartDisposition,
    StartResponseDrift,
    is_execution_attempt_ref,
    parse_attempt_start_response,
    prepare_attempt_start,
)
from magnet_provider.job_input import (
    AdmittedFeedInputFacts,
    JobInputError,
    VerifiedJobInput,
    parse_job_input_read_response,
)
from magnet_provider.protocol_values import (
    is_sha256_fingerprint,
    render_api_utc_timestamp,
)
from magnet_provider.run_generation import (
    RunGenerationIdentity,
    run_generation_admits,
    run_generation_fingerprint,
)
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentStore,
    TerminalIntentUnavailable,
)
from magnet_provider.text_provenance import ModelGeneratedText


_SAFE_CODED_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)
_LOGGER = logging.getLogger(__name__)


class ControllerValueError(ValueError):
    """A caller-constructed controller value violates its local contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"controller value rejected: {reason}")


@dataclass(frozen=True, slots=True)
class SelectedJob:
    input_facts: AdmittedFeedInputFacts
    analysis_kind_ref: str
    created_at: datetime

    def __post_init__(self) -> None:
        _validate_selection(self)


@dataclass(frozen=True, slots=True)
class ClassifiedAnalysisFailure:
    """A determinate processor failure before API publication policy.

    Reported prose retains its model provenance so publication remains an
    explicit policy decision rather than an accidental conversion to trusted
    product copy.
    """

    kind: str
    reported_message: ModelGeneratedText | None = None

    def __post_init__(self) -> None:
        _validate_classified_failure(self)


@dataclass(frozen=True, slots=True)
class AnalysisFailed:
    """The exact failure pair authorized for the API attempt."""

    failure_code: str
    failure_message: str

    def __post_init__(self) -> None:
        _validate_failure(self)


@dataclass(frozen=True, slots=True)
class AnalysisSucceeded:
    result_schema_id: str
    canonical_result: bytes

    def __post_init__(self) -> None:
        _validate_success(self)


@dataclass(frozen=True, slots=True)
class AnalysisIndeterminate:
    """The provider cannot establish an exact outcome; preserve the Attempt."""


@dataclass(frozen=True, slots=True)
class AnalysisUnavailable:
    """Certify that re-invoking this immutable request is safe in this Attempt.

    Retry-safe observations or remote calls may have occurred, but a processor
    must not return this after a non-repeatable analysis effect.
    """

    kind: str

    def __post_init__(self) -> None:
        _validate_analysis_unavailability(self)


@dataclass(frozen=True, slots=True)
class ReportedFailurePublication:
    """Authorize one API failure code with the occurrence's reported message."""

    failure_code: str

    def __post_init__(self) -> None:
        try:
            require_failure_code(self.failure_code)
        except AttemptOutcomeError:
            raise ControllerValueError(
                "invalid_reported_failure_publication"
            ) from None


@dataclass(frozen=True, slots=True)
class AnalysisFailureRule:
    """Map one classified kind to a local, fixed, or reported disposition."""

    kind: str
    publication: AnalysisFailed | ReportedFailurePublication | None

    def __post_init__(self) -> None:
        _validate_failure_rule(self)


@dataclass(frozen=True, slots=True)
class AnalysisFailurePolicy:
    """The complete immutable disposition table for one selected processor."""

    rules: tuple[AnalysisFailureRule, ...]

    def __post_init__(self) -> None:
        _validate_failure_policy(self)

    def resolve(
        self,
        failure: ClassifiedAnalysisFailure,
        /,
    ) -> AnalysisFailed | None:
        """Return an authorized API pair, or ``None`` for a local hold."""

        for rule in self.rules:
            if rule.kind != failure.kind:
                continue
            match rule.publication:
                case None:
                    return None
                case AnalysisFailed():
                    return rule.publication
                case ReportedFailurePublication(failure_code=failure_code):
                    if failure.reported_message is None:
                        raise ControllerValueError(
                            "analysis_failure_message_missing"
                        )
                    return AnalysisFailed(
                        failure_code,
                        failure.reported_message,
                    )
        raise ControllerValueError("analysis_failure_kind_unknown")


AnalysisOutcome: TypeAlias = (
    AnalysisSucceeded
    | ClassifiedAnalysisFailure
    | AnalysisIndeterminate
    | AnalysisUnavailable
)

AnalysisRetryLoopExit: TypeAlias = (
    AnalysisSucceeded | ClassifiedAnalysisFailure | AnalysisIndeterminate
)


@dataclass(frozen=True, slots=True)
class RunAuthority:
    generation: RunGenerationIdentity
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy: AnalysisFailurePolicy

    def __post_init__(self) -> None:
        _validate_authority(self)


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    provider_attempt_key: str
    job_input: VerifiedJobInput

    def __post_init__(self) -> None:
        _validate_analysis_request(self)


@dataclass(frozen=True, slots=True)
class ExistingInProgress:
    """A replayed active Attempt and its API receipt time.

    ``started_at`` is retained for operator evidence only. The replayed state,
    not timestamp freshness, requires the provider to hold this lane.
    """

    provider_attempt_key: str
    execution_attempt_ref: str
    started_at: datetime

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)
        if (
            type(self.started_at) is not datetime
            or self.started_at.tzinfo is not UTC
        ):
            raise ControllerValueError("started_at_type")


@dataclass(frozen=True, slots=True)
class ExistingTerminal:
    start_receipt: AttemptStartReceipt

    def __post_init__(self) -> None:
        if type(self.start_receipt) is not AttemptStartReceipt:
            raise ControllerValueError("start_receipt_type")
        if self.start_receipt.disposition not in {
            StartDisposition.REPLAYED_SUCCEEDED,
            StartDisposition.REPLAYED_FAILED,
        }:
            raise ControllerValueError("existing_terminal_receipt")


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
class JobCancelled:
    """Server A cancelled the Job and local analysis has reached a stop."""

    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


class ProviderProtocolFailureReason(Enum):
    INVALID_SUCCESS_ENVELOPE = "invalid_success_envelope"
    UNEXPECTED_RESPONSE = "unexpected_response"
    BAD_REQUEST = "bad_request"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORIZATION_DENIED = "authorization_denied"


def _validate_protocol_failure_reason(
    reason: ProviderProtocolFailureReason | None,
) -> None:
    if reason is not None and type(reason) is not ProviderProtocolFailureReason:
        raise ControllerValueError("provider_protocol_failure_reason")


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
    protocol_failure_reason: ProviderProtocolFailureReason | None = None

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _validate_protocol_failure_reason(self.protocol_failure_reason)


class TerminalReconciliationReason(Enum):
    EXECUTION_ATTEMPT_NOT_FOUND = "execution_attempt_not_found"
    EXECUTION_ATTEMPT_CONFLICT = "execution_attempt_conflict"
    DELIVERY_PROVEN_NOT_COMMITTED = "delivery_proven_not_committed"
    DELIVERY_COMMIT_POSSIBLE = "delivery_commit_possible"


def _validate_terminal_protocol_failure_reason(
    reason: TerminalReconciliationReason,
    protocol_failure_reason: ProviderProtocolFailureReason | None,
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
        raise ControllerValueError("terminal_protocol_failure_reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class CompleteReconciliationNeeded:
    reason: TerminalReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    protocol_failure_reason: ProviderProtocolFailureReason | None = None

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise ControllerValueError("terminal_reconciliation_reason")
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
    protocol_failure_reason: ProviderProtocolFailureReason | None = None

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise ControllerValueError("terminal_reconciliation_reason")
        _validate_terminal_protocol_failure_reason(
            self.reason,
            self.protocol_failure_reason,
        )
        _validate_terminal_evidence_fields(self)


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
            raise ControllerValueError("analysis_reconciliation_reason")
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


def _validate_response_reason(reason: object) -> None:
    """Bound parser diagnostics before retaining them as reconciliation evidence."""

    if type(reason) is not str or _SAFE_CODED_REASON.fullmatch(reason) is None:
        raise ControllerValueError("response_reconciliation_reason")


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
    | CompleteReconciliationNeeded
    | FailReconciliationNeeded
    | InvalidStartResponseEvidence
    | DriftingStartResponseEvidence
    | InvalidCompleteResponseEvidence
    | DriftingCompleteResponseEvidence
    | InvalidFailResponseEvidence
    | DriftingFailResponseEvidence
)


class FatalRunError(RuntimeError):
    """The run cannot safely continue; reconciliation may still be required."""

    def __init__(
        self,
        reason: str,
        *,
        reconciliation: ReconciliationEvidence | None = None,
    ) -> None:
        if (
            type(reason) is not str
            or _SAFE_FAILURE_REASON.fullmatch(reason) is None
        ):
            raise ControllerValueError("fatal_reason")
        if reconciliation is not None and type(reconciliation) not in (
            StartReconciliationNeeded,
            AnalysisReconciliationNeeded,
            CompleteReconciliationNeeded,
            FailReconciliationNeeded,
            InvalidStartResponseEvidence,
            DriftingStartResponseEvidence,
            InvalidCompleteResponseEvidence,
            DriftingCompleteResponseEvidence,
            InvalidFailResponseEvidence,
            DriftingFailResponseEvidence,
        ):
            raise ControllerValueError("fatal_reconciliation_type")
        self.reason = reason
        self.reconciliation = reconciliation
        super().__init__(f"run one stopped: {reason}")
@dataclass(frozen=True, slots=True)
class ProviderJobNotFound:
    """Server A authoritatively reports no provider-visible matching Job."""


@dataclass(frozen=True, slots=True)
class JobInputReadUnavailable:
    """No authoritative Job input-read outcome was available."""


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
class ExecutionAttemptUnavailable:
    commit_certainty: ExecutionAttemptCommitCertainty

    def __post_init__(self) -> None:
        if type(self.commit_certainty) is not ExecutionAttemptCommitCertainty:
            raise ControllerValueError("execution_attempt_commit_certainty")


@dataclass(frozen=True, slots=True)
class ExecutionAttemptNotFound:
    """Server A exposes no matching provider-visible execution attempt."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptReadUnavailable:
    """Server A supplied no authoritative lifecycle snapshot."""


@dataclass(frozen=True, slots=True)
class ExecutionAttemptConflict:
    """The requested attempt mutation conflicts with Server A's committed facts."""


_TerminalDeliveryOutcome: TypeAlias = (
    bytes
    | ExecutionAttemptUnavailable
    | ExecutionAttemptNotFound
    | ExecutionAttemptConflict
    | ProviderProtocolFailure
)


class ProviderProtocolClient(Protocol):
    """Expose typed provider-API effects without transport-specific policy.

    Mutation methods preserve whether failed delivery was proven not committed
    or may have committed; the controller cannot recover that fact from an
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
    ) -> _TerminalDeliveryOutcome: ...

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> _TerminalDeliveryOutcome: ...


class ProviderAnalysisProcessor(Protocol):
    """Run opaque analysis while leaving Job and Attempt effects to this module.

    The controller passes one immutable admitted request. ``AnalysisUnavailable``
    is a positive retry-safety claim about that same request inside the current
    Attempt, not a generic failure result.
    """

    @property
    def analysis_kind_ref(self) -> str: ...

    async def ensure_ready(self) -> bool:
        """Establish bounded readiness; return false only for unavailability."""

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        """Analyze one admitted request while reporting implementation-neutral phases."""

        ...


@dataclass(slots=True)
class _AttemptProgressState:
    last_attempted_phase: AttemptProgressPhase | None = None
    last_attempted_condition_code: str | None = None


@dataclass(frozen=True, slots=True)
class _BoundAttemptProgressReporter:
    """Bind generic phases to one freshly admitted Server A attempt.

    Remote rejection or uncertainty is logged and absorbed because progress is
    observation, not lifecycle authority. Invalid local values and impossible
    adapter result types still raise so the controller preserves the attempt
    for reconciliation.
    """

    provider_client: ProviderProtocolClient
    provider_attempt_key: str
    execution_attempt_ref: str
    _state: _AttemptProgressState = field(
        default_factory=_AttemptProgressState,
        init=False,
        repr=False,
        compare=False,
    )

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        if self._state.last_attempted_phase is AttemptProgressPhase.RUNNING:
            if phase is not AttemptProgressPhase.RUNNING:
                raise _ProgressReportingError
        command_failed = False
        try:
            command = prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=self._state.last_attempted_condition_code,
            )
        except AttemptProgressError:
            command_failed = True
        if command_failed:
            raise _ProgressReportingError
        if (
            phase is self._state.last_attempted_phase
            and command.condition_code
            == self._state.last_attempted_condition_code
        ):
            return
        await self._submit(command)

    async def report_condition(self, condition_code: str | None, /) -> None:
        phase = self._state.last_attempted_phase
        if phase is None:
            raise _ProgressReportingError
        command_failed = False
        try:
            command = prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=condition_code,
            )
        except AttemptProgressError:
            command_failed = True
        if command_failed:
            raise _ProgressReportingError
        if condition_code == self._state.last_attempted_condition_code:
            return
        await self._submit(command)

    async def _submit(self, command: PreparedAttemptProgress, /) -> None:
        # Progress is best-effort observation. Remember the invocation before
        # I/O because an unconfirmed response may still mean Server A committed
        # it; replaying that snapshot would invent operational retry traffic.
        self._state.last_attempted_phase = command.phase
        self._state.last_attempted_condition_code = command.condition_code
        adapter_failed = False
        try:
            delivery = await self.provider_client.report_attempt_progress(command)
        except Exception:
            adapter_failed = True
        # Raise outside the adapter handler so private remote detail cannot
        # survive as this boundary failure's exception context.
        if adapter_failed:
            raise _ProgressAdapterRaised
        if type(delivery) is bytes:
            try:
                updated_at = parse_attempt_progress_response(
                    delivery,
                    command=command,
                )
            except InvalidProgressResponse as exc:
                reason = f"invalid_response:{exc.reason}"
            except ProgressResponseDrift as exc:
                reason = f"response_drift:{exc.reason}"
            else:
                _LOGGER.info(
                    "provider_event=progress_confirmed "
                    "provider_attempt_key=%s execution_attempt_ref=%s "
                    "phase=%s condition_code=%s updated_at=%s",
                    self.provider_attempt_key,
                    self.execution_attempt_ref,
                    command.phase.value,
                    (
                        "null"
                        if command.condition_code is None
                        else f'"{command.condition_code}"'
                    ),
                    render_api_utc_timestamp(updated_at),
                )
                return
        elif type(delivery) is ExecutionAttemptUnavailable:
            reason = f"delivery_unavailable:{delivery.commit_certainty.value}"
        elif type(delivery) is ExecutionAttemptNotFound:
            reason = "attempt_not_found"
        elif type(delivery) is ExecutionAttemptConflict:
            reason = "attempt_conflict"
        elif type(delivery) is ProviderProtocolFailure:
            reason = (
                f"protocol:{delivery.reason.value}:"
                f"{delivery.commit_certainty.value}"
            )
        else:
            raise _ProgressReportingError
        # Keep an unconfirmed observation visible without converting completed
        # analysis work into an invented scientific failure or reconciliation
        # requirement. The reason retains commit uncertainty for operators.
        _LOGGER.warning(
            "provider_event=progress_unconfirmed "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "phase=%s condition_code=%s reason=%s",
            self.provider_attempt_key,
            self.execution_attempt_ref,
            command.phase.value,
            (
                "null"
                if command.condition_code is None
                else f'"{command.condition_code}"'
            ),
            reason,
        )


class _ProgressReportingError(RuntimeError):
    """A progress failure requires controller-owned classification."""


class _ProgressAdapterRaised(_ProgressReportingError):
    """The provider adapter raised while submitting a progress snapshot."""


def _terminal_delivery_reconciliation_reason(
    outcome: (
        ExecutionAttemptUnavailable
        | ExecutionAttemptNotFound
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ),
    *,
    cumulative_commit_possible: bool,
) -> TerminalReconciliationReason:
    """Classify terminal evidence without downgrading earlier ambiguity."""

    if type(outcome) in (
        ExecutionAttemptUnavailable,
        ProviderProtocolFailure,
    ):
        return (
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            if cumulative_commit_possible
            or outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
        )
    if type(outcome) is ExecutionAttemptNotFound:
        # Exact prior commitment would replay. These authoritative stored-state
        # answers therefore resolve, rather than downgrade, transport ambiguity.
        return TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
    if type(outcome) is ExecutionAttemptConflict:
        return TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    raise AssertionError("terminal delivery fact type was not closed")


_TerminalDeliveryCall: TypeAlias = Callable[
    [], Awaitable[_TerminalDeliveryOutcome]
]


# Store retries share only a typed cause and callable shape. Distinct parameter
# names preserve whether retention or retirement is blocked; transport
# redelivery has no store error and therefore uses a zero-argument port.
_TerminalStoreRetryWait: TypeAlias = Callable[
    [TerminalIntentUnavailable], Awaitable[bool]
]
_TerminalRedeliveryWait: TypeAlias = Callable[[], Awaitable[bool]]
_AttemptObservationAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
_AttemptObservationWait: TypeAlias = Callable[[], Awaitable[bool]]
_AnalysisAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
_AnalysisRetryWait: TypeAlias = Callable[[], Awaitable[bool]]


class _TerminalAdapterRaised(RuntimeError):
    """The provider adapter raised while an exact terminal command was sent."""


async def _deliver_terminal(
    deliver: _TerminalDeliveryCall,
    *,
    prior_commit_possible: bool,
    wait_before_redelivery: _TerminalRedeliveryWait,
) -> tuple[_TerminalDeliveryOutcome, bool]:
    """Pace exact redelivery while retaining cumulative commit uncertainty."""

    commit_possible = prior_commit_possible
    while True:
        try:
            outcome = await deliver()
        except Exception:
            # Keep adapter failures distinct from failures in process-owned
            # pacing or status publication; only the former is delivery-ambiguous.
            raise _TerminalAdapterRaised from None
        if (
            type(outcome) in {ExecutionAttemptUnavailable, ProviderProtocolFailure}
            and outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            commit_possible = True
        if type(outcome) is not ExecutionAttemptUnavailable:
            return outcome, commit_possible
        if not await wait_before_redelivery():
            return outcome, commit_possible


_TerminalIntentOutcome: TypeAlias = (
    AttemptCompleteReceipt
    | AttemptFailReceipt
    | JobCancelled
    | CompleteReconciliationNeeded
    | FailReconciliationNeeded
)


async def _deliver_terminal_intent(
    intent: TerminalIntent,
    *,
    provider_client: ProviderProtocolClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: _TerminalRedeliveryWait,
) -> _TerminalIntentOutcome:
    """Deliver one retained command and classify only command-bound evidence."""

    if type(intent) is not TerminalIntent:
        raise FatalRunError("terminal_intent_type")
    command = intent.command
    attempt_key = intent.provider_attempt_key
    execution_attempt_ref = command.execution_attempt_ref
    command_sha256 = "sha256:" + sha256(command.canonical_body).hexdigest()
    if type(command) is PreparedAttemptComplete:
        try:
            outcome, commit_possible = await _deliver_terminal(
                lambda: provider_client.complete_attempt(command),
                prior_commit_possible=prior_delivery_commit_possible,
                wait_before_redelivery=wait_before_redelivery,
            )
        except _TerminalAdapterRaised:
            raise FatalRunError(
                "provider_complete_delivery_exception",
                reconciliation=CompleteReconciliationNeeded(
                    reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        if type(outcome) is ProviderProtocolFailure:
            reconciliation = CompleteReconciliationNeeded(
                reason=_terminal_delivery_reconciliation_reason(
                    outcome,
                    cumulative_commit_possible=commit_possible,
                ),
                provider_attempt_key=attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
                protocol_failure_reason=outcome.reason,
            )
            raise FatalRunError(
                f"provider_complete_delivery:{outcome.reason.value}",
                reconciliation=reconciliation,
            ) from None
        if type(outcome) in (
            ExecutionAttemptUnavailable,
            ExecutionAttemptNotFound,
            ExecutionAttemptConflict,
        ):
            if (
                type(outcome) is ExecutionAttemptConflict
                and await _completion_conflict_is_job_cancellation(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=intent.job_ref,
                )
            ):
                return JobCancelled(
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                )
            return CompleteReconciliationNeeded(
                reason=_terminal_delivery_reconciliation_reason(
                    outcome,
                    cumulative_commit_possible=commit_possible,
                ),
                provider_attempt_key=attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            )
        try:
            receipt = parse_attempt_complete_response(outcome, command=command)
        except InvalidCompleteResponse as exc:
            raise FatalRunError(
                f"invalid_complete_response:{exc.reason}",
                reconciliation=InvalidCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        except CompleteResponseDrift as exc:
            # The parser attaches only structurally safe response facts. Emit
            # the useful receipt identity here, then keep durable
            # reconciliation limited to local command identity and the reason.
            response = exc.response
            _LOGGER.error(
                "provider_event=attempt_complete_response_drift "
                "reason=%s provider_attempt_key=%s "
                "response_execution_attempt_ref=%s "
                "response_analysis_result_ref=%s "
                "response_committed_at=%s response_replayed=%s",
                exc.reason,
                attempt_key,
                response.execution_attempt_ref,
                response.analysis_result_ref,
                render_api_utc_timestamp(response.committed_at),
                "true" if response.replayed else "false",
            )
            raise FatalRunError(
                f"drifting_complete_response:{exc.reason}",
                reconciliation=DriftingCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        _LOGGER.info(
            "provider_event=attempt_completed provider_attempt_key=%s "
            "execution_attempt_ref=%s analysis_result_ref=%s committed_at=%s "
            "replayed=%s",
            attempt_key,
            receipt.execution_attempt_ref,
            receipt.analysis_result_ref,
            render_api_utc_timestamp(receipt.committed_at),
            "true" if receipt.replayed else "false",
        )
        return receipt

    if type(command) is not PreparedAttemptFail:
        raise FatalRunError("terminal_intent_command_type")
    try:
        outcome, commit_possible = await _deliver_terminal(
            lambda: provider_client.fail_attempt(command),
            prior_commit_possible=prior_delivery_commit_possible,
            wait_before_redelivery=wait_before_redelivery,
        )
    except _TerminalAdapterRaised:
        raise FatalRunError(
            "provider_fail_delivery_exception",
            reconciliation=FailReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    if type(outcome) is ProviderProtocolFailure:
        reconciliation = FailReconciliationNeeded(
            reason=_terminal_delivery_reconciliation_reason(
                outcome,
                cumulative_commit_possible=commit_possible,
            ),
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
            protocol_failure_reason=outcome.reason,
        )
        raise FatalRunError(
            f"provider_fail_delivery:{outcome.reason.value}",
            reconciliation=reconciliation,
        ) from None
    if type(outcome) in (
        ExecutionAttemptUnavailable,
        ExecutionAttemptNotFound,
        ExecutionAttemptConflict,
    ):
        return FailReconciliationNeeded(
            reason=_terminal_delivery_reconciliation_reason(
                outcome,
                cumulative_commit_possible=commit_possible,
            ),
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
        )
    try:
        receipt = parse_attempt_fail_response(outcome, command=command)
    except InvalidFailResponse as exc:
        raise FatalRunError(
            f"invalid_fail_response:{exc.reason}",
            reconciliation=InvalidFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    except FailResponseDrift as exc:
        raise FatalRunError(
            f"drifting_fail_response:{exc.reason}",
            reconciliation=DriftingFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    _LOGGER.info(
        "provider_event=attempt_failed provider_attempt_key=%s "
        "execution_attempt_ref=%s failure_code=%s committed_at=%s replayed=%s",
        attempt_key,
        receipt.execution_attempt_ref,
        command.failure_code,
        render_api_utc_timestamp(receipt.committed_at),
        "true" if receipt.replayed else "false",
    )
    return receipt


async def deliver_retained_terminal_intent(
    intent: TerminalIntent,
    *,
    terminal_intents: TerminalIntentStore,
    provider_client: ProviderProtocolClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: _TerminalRedeliveryWait,
    wait_before_retirement_retry: _TerminalStoreRetryWait,
) -> _TerminalIntentOutcome:
    """Deliver an existing obligation without downgrading earlier uncertainty."""

    outcome = await _deliver_terminal_intent(
        intent,
        provider_client=provider_client,
        prior_delivery_commit_possible=prior_delivery_commit_possible,
        wait_before_redelivery=wait_before_redelivery,
    )
    if type(outcome) not in (
        AttemptCompleteReceipt,
        AttemptFailReceipt,
        JobCancelled,
    ):
        return outcome
    while True:
        try:
            terminal_intents.clear(intent)
            return outcome
        except TerminalIntentUnavailable as error:
            if await wait_before_retirement_retry(error):
                continue
            raise FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None
        except TerminalIntentError as error:
            _report_terminal_store_failure(error)
            raise FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None


async def _retain_and_deliver_terminal_intent(
    *,
    terminal_intents: TerminalIntentStore,
    provider_attempt_key: str,
    job_ref: str,
    command: PreparedAttemptComplete | PreparedAttemptFail,
    provider_client: ProviderProtocolClient,
    wait_before_retention_retry: _TerminalStoreRetryWait,
    wait_before_redelivery: _TerminalRedeliveryWait,
    wait_before_retirement_retry: _TerminalStoreRetryWait,
) -> _TerminalIntentOutcome:
    while True:
        try:
            intent = terminal_intents.retain(
                provider_attempt_key=provider_attempt_key,
                job_ref=job_ref,
                command=command,
            )
            break
        except TerminalIntentUnavailable as error:
            if await wait_before_retention_retry(error):
                continue
            raise FatalRunError(
                f"terminal_intent_retention_{error.reason}",
                reconciliation=_terminal_reconciliation_for_command(
                    command,
                    provider_attempt_key=provider_attempt_key,
                    reason=(
                        TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                ),
            ) from None
        except TerminalIntentError as error:
            _report_terminal_store_failure(error)
            raise FatalRunError(
                f"terminal_intent_retention_{error.reason}",
                reconciliation=_terminal_reconciliation_for_command(
                    command,
                    provider_attempt_key=provider_attempt_key,
                    reason=(
                        TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                ),
            ) from None
    return await deliver_retained_terminal_intent(
        intent,
        terminal_intents=terminal_intents,
        provider_client=provider_client,
        prior_delivery_commit_possible=False,
        wait_before_redelivery=wait_before_redelivery,
        wait_before_retirement_retry=wait_before_retirement_retry,
    )


def _report_terminal_store_failure(error: TerminalIntentError) -> None:
    _LOGGER.warning(
        "provider_event=terminal_intent_store_failed operation=%s reason=%s",
        error.operation,
        error.reason,
    )


def _terminal_reconciliation_for_command(
    command: PreparedAttemptComplete | PreparedAttemptFail,
    *,
    provider_attempt_key: str,
    reason: TerminalReconciliationReason,
) -> CompleteReconciliationNeeded | FailReconciliationNeeded:
    facts = {
        "reason": reason,
        "provider_attempt_key": provider_attempt_key,
        "execution_attempt_ref": command.execution_attempt_ref,
        "terminal_command_sha256": (
            "sha256:" + sha256(command.canonical_body).hexdigest()
        ),
    }
    match command:
        case PreparedAttemptComplete():
            return CompleteReconciliationNeeded(**facts)
        case PreparedAttemptFail():
            return FailReconciliationNeeded(**facts)


_RunOneOutcome: TypeAlias = (
    AttemptCompleteReceipt
    | AttemptFailReceipt
    | ExistingInProgress
    | ExistingTerminal
    | SelectionNotAdmitted
    | StaleSelection
    | InputReadUnavailable
    | AnalysisProcessorUnavailable
    | JobCancelled
    | StartConflict
    | StartNotDelivered
    | StartReconciliationNeeded
    | CompleteReconciliationNeeded
    | FailReconciliationNeeded
    | AnalysisReconciliationNeeded
)


async def run_one(
    selection: SelectedJob,
    *,
    implementation_ref: str,
    authority: RunAuthority,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
    terminal_intents: TerminalIntentStore,
    report_attempt_observation_availability: _AttemptObservationAvailability,
    wait_before_attempt_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: _TerminalStoreRetryWait,
    wait_before_terminal_redelivery: _TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: _TerminalStoreRetryWait,
) -> _RunOneOutcome:
    """Run one Job while durably retaining any exact terminal obligation.

    Complete/fail unavailability admits paced redelivery while this process is
    live and across replacement. Start ambiguity remains reconciliation because
    it cannot authorize analysis takeover.
    """

    operation = _run_one_lifecycle(
        selection,
        implementation_ref=implementation_ref,
        authority=authority,
        provider_client=provider_client,
        analysis_processor=analysis_processor,
        terminal_intents=terminal_intents,
        report_attempt_observation_availability=(
            report_attempt_observation_availability
        ),
        wait_before_attempt_observation=wait_before_attempt_observation,
        report_analysis_availability=report_analysis_availability,
        wait_before_analysis_retry=wait_before_analysis_retry,
        maximum_cancellation_observation_gap_seconds=(
            maximum_cancellation_observation_gap_seconds
        ),
        wait_before_terminal_retention_retry=(
            wait_before_terminal_retention_retry
        ),
        wait_before_terminal_redelivery=wait_before_terminal_redelivery,
        wait_before_terminal_retirement_retry=(
            wait_before_terminal_retirement_retry
        ),
    )
    # The public frame is the durable exception boundary. Release all lifecycle
    # inputs before awaiting so a detached fatal error retains only its closed
    # reason and reconciliation evidence through this frame.
    del selection, implementation_ref, authority
    del provider_client, analysis_processor, terminal_intents
    del report_attempt_observation_availability
    del wait_before_attempt_observation
    del report_analysis_availability, wait_before_analysis_retry
    del wait_before_terminal_retention_retry
    del wait_before_terminal_redelivery, wait_before_terminal_retirement_retry
    try:
        return await operation
    except FatalRunError as error:
        fatal_error = error
    finally:
        del operation

    # The private lifecycle frame may have handled raw input, response, or
    # adapter exceptions. Its typed reconciliation is safe; its traceback and
    # incidental Python exception links are not part of that contract.
    fatal_error.__traceback__ = None
    fatal_error.__context__ = None
    fatal_error.__cause__ = None
    raise fatal_error from None


async def _run_one_lifecycle(
    selection: SelectedJob,
    *,
    implementation_ref: str,
    authority: RunAuthority,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
    terminal_intents: TerminalIntentStore,
    report_attempt_observation_availability: _AttemptObservationAvailability,
    wait_before_attempt_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: _TerminalStoreRetryWait,
    wait_before_terminal_redelivery: _TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: _TerminalStoreRetryWait,
) -> _RunOneOutcome:
    """Own the explicit sequential lifecycle inside one detachable frame."""

    if type(selection) is not SelectedJob:
        raise FatalRunError("selection_type")
    if type(authority) is not RunAuthority:
        raise FatalRunError("authority_type")
    feed = selection.input_facts
    selected_analysis_kind = selection.analysis_kind_ref
    generation = authority.generation
    provider_ref = generation.provider_ref
    analysis_kind_ref = generation.analysis_kind_ref
    # This hash compresses the frozen generation for attempt identity; it is
    # not an independently configurable authority fact. Deriving it at the sole
    # consumer prevents composition from supplying two versions of one truth.
    generation_fingerprint = run_generation_fingerprint(generation)
    result_schema_id = authority.result_schema_id
    maximum_result_bytes = authority.maximum_result_bytes
    failure_policy = authority.failure_policy
    if not run_generation_admits(generation, created_at=selection.created_at):
        return SelectionNotAdmitted()
    if selected_analysis_kind != analysis_kind_ref:
        return SelectionNotAdmitted()

    processor_analysis_kind_ref = analysis_processor.analysis_kind_ref
    if not is_analysis_kind_ref(processor_analysis_kind_ref):
        raise FatalRunError("processor_analysis_kind_ref")
    if processor_analysis_kind_ref != analysis_kind_ref:
        raise FatalRunError("processor_analysis_kind_mismatch")
    attempt_key = provider_attempt_key(
        provider_ref=provider_ref,
        run_generation_fingerprint=generation_fingerprint,
        job_ref=feed.job_ref,
        input_fingerprint=feed.input_fingerprint,
    )
    try:
        input_read_outcome = await provider_client.read_job_input(
            job_ref=feed.job_ref,
            analysis_kind_ref=analysis_kind_ref,
        )
    except Exception:
        raise FatalRunError("provider_input_delivery_exception") from None
    if type(input_read_outcome) is ProviderProtocolFailure:
        raise FatalRunError(
            f"provider_input_delivery:{input_read_outcome.reason.value}"
        ) from None
    if type(input_read_outcome) is JobInputReadUnavailable:
        return InputReadUnavailable()
    if type(input_read_outcome) is ProviderJobNotFound:
        return StaleSelection()
    try:
        job_input = parse_job_input_read_response(input_read_outcome, feed=feed)
    except JobInputError as exc:
        raise FatalRunError(
            f"invalid_job_input_response:{exc.reason}"
        ) from None

    try:
        processor_ready = await analysis_processor.ensure_ready()
    except Exception:
        raise FatalRunError(
            "analysis_processor_readiness_exception"
        ) from None
    # Readiness is the last reversible gate before the start mutation. Keep it
    # inside the lifecycle owner so no caller can attach too early or begin an
    # attempt before its analysis implementation is available.
    if type(processor_ready) is not bool:
        raise FatalRunError("analysis_processor_readiness_result")
    if not processor_ready:
        return AnalysisProcessorUnavailable()

    start_command = prepare_attempt_start(
        job_ref=feed.job_ref,
        provider_ref=provider_ref,
        provider_attempt_key=attempt_key,
    )
    try:
        start_outcome = await provider_client.start_attempt(start_command)
    except Exception:
        raise FatalRunError(
            "provider_start_delivery_exception",
            reconciliation=StartReconciliationNeeded(attempt_key),
        ) from None
    if type(start_outcome) is ProviderProtocolFailure:
        start_reconciliation = None
        if (
            start_outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            start_reconciliation = StartReconciliationNeeded(
                attempt_key,
                protocol_failure_reason=start_outcome.reason,
            )
        raise FatalRunError(
            f"provider_start_delivery:{start_outcome.reason.value}",
            reconciliation=start_reconciliation,
        ) from None
    if type(start_outcome) is ExecutionAttemptUnavailable:
        if (
            start_outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            return StartReconciliationNeeded(attempt_key)
        return StartNotDelivered()
    if type(start_outcome) is ProviderJobNotFound:
        return StaleSelection()
    if type(start_outcome) is ExecutionAttemptConflict:
        return StartConflict(attempt_key)
    try:
        start_receipt = parse_attempt_start_response(
            start_outcome,
            command=start_command,
            expected_analysis_kind_ref=analysis_kind_ref,
        )
    except InvalidStartResponse as exc:
        raise FatalRunError(
            f"invalid_start_response:{exc.reason}",
            reconciliation=InvalidStartResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=attempt_key,
            ),
        ) from None
    except StartResponseDrift as exc:
        # Preserve bounded response evidence in the operator log before the
        # reconciliation carrier deliberately reduces it to local identity and
        # a closed reason. The original response bytes never cross this seam.
        response = exc.response
        _LOGGER.error(
            "provider_event=attempt_start_response_drift reason=%s "
            "provider_attempt_key=%s response_execution_attempt_ref=%s "
            "response_job_ref=%s response_state=%s "
            "response_started_at=%s response_replayed=%s",
            exc.reason,
            attempt_key,
            response.execution_attempt_ref,
            response.job_ref,
            response.state,
            render_api_utc_timestamp(response.started_at),
            "true" if response.replayed else "false",
        )
        raise FatalRunError(
            f"drifting_start_response:{exc.reason}",
            reconciliation=DriftingStartResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=attempt_key,
            ),
        ) from None
    if start_receipt.disposition is StartDisposition.REPLAYED_IN_PROGRESS:
        return ExistingInProgress(
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            started_at=start_receipt.started_at,
        )
    if start_receipt.disposition is not StartDisposition.FRESH_IN_PROGRESS:
        return ExistingTerminal(start_receipt)

    _LOGGER.info(
        "provider_event=attempt_started job_ref=%s provider_attempt_key=%s "
        "execution_attempt_ref=%s started_at=%s",
        feed.job_ref,
        attempt_key,
        start_receipt.execution_attempt_ref,
        render_api_utc_timestamp(start_receipt.started_at),
    )

    request = AnalysisRequest(provider_attempt_key=attempt_key, job_input=job_input)

    def analysis_reconciliation(
        reason: AnalysisReconciliationReason,
    ) -> AnalysisReconciliationNeeded:
        return AnalysisReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
        )

    try:
        # Attempt identity and its effects exist only after fresh admission.
        # Server A is the Job-cancellation authority, so its observation races
        # the opaque processor without entering the model-specific interface.
        outcome = await _process_while_job_is_active(
            request,
            implementation_ref=implementation_ref,
            analysis_kind_ref=analysis_kind_ref,
            job_ref=feed.job_ref,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            provider_client=provider_client,
            analysis_processor=analysis_processor,
            report_observation_availability=(
                report_attempt_observation_availability
            ),
            wait_before_observation=wait_before_attempt_observation,
            report_analysis_availability=report_analysis_availability,
            wait_before_analysis_retry=wait_before_analysis_retry,
            maximum_observation_gap_seconds=(
                maximum_cancellation_observation_gap_seconds
            ),
            progress=_BoundAttemptProgressReporter(
                provider_client=provider_client,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
            ),
        )
    except _JobCancellationObserved:
        return JobCancelled(
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
        )
    except _AttemptObservationError as exc:
        reason = AnalysisReconciliationReason.ATTEMPT_OBSERVATION_FAILED
        # Keep cause and effect distinct: this event gives operators the safe,
        # closed observation cause; the process root separately publishes the
        # resulting reconciliation hold.
        _LOGGER.warning(
            "provider_event=attempt_observation_failed "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "failure_reason=%s",
            attempt_key,
            start_receipt.execution_attempt_ref,
            exc.reason,
        )
        raise FatalRunError(
            f"{reason.value}:{exc.reason}",
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except _ProgressReportingError:
        reason = AnalysisReconciliationReason.PROGRESS_REPORTING_FAILURE
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except _InvalidProcessorAnalysisOutcome:
        reason = AnalysisReconciliationReason.INVALID_OUTCOME_TYPE
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except Exception:
        reason = AnalysisReconciliationReason.PROCESSOR_EXCEPTION
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    if type(outcome) is AnalysisUnavailable:
        reason = AnalysisReconciliationReason.UNAVAILABILITY_ESCAPED_RETRY_BOUNDARY
        _LOGGER.error(
            "provider_event=analysis_retry_boundary_violation "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "unavailability_kind=%s "
            "implementation_ref=%s analysis_kind_ref=%s",
            attempt_key,
            start_receipt.execution_attempt_ref,
            outcome.kind,
            implementation_ref,
            analysis_kind_ref,
        )
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        )
    if type(outcome) is AnalysisIndeterminate:
        return analysis_reconciliation(
            AnalysisReconciliationReason.INDETERMINATE
        )
    if type(outcome) is AnalysisSucceeded:
        if outcome.result_schema_id != result_schema_id:
            reason = AnalysisReconciliationReason.RESULT_SCHEMA_NOT_ALLOWED
            raise FatalRunError(
                reason.value,
                reconciliation=analysis_reconciliation(reason),
            )
        if len(outcome.canonical_result) > maximum_result_bytes:
            reason = AnalysisReconciliationReason.RESULT_TOO_LARGE
            raise FatalRunError(
                reason.value,
                reconciliation=analysis_reconciliation(reason),
            )

        # Authority already proved this schema/size pair fits the exact
        # envelope. Rejection here is an internal invariant failure, not a
        # processor result that can honestly be projected as a run outcome.
        complete_command = prepare_attempt_complete(
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            result_schema_id=outcome.result_schema_id,
            canonical_result=outcome.canonical_result,
        )
        return await _retain_and_deliver_terminal_intent(
            terminal_intents=terminal_intents,
            provider_attempt_key=attempt_key,
            job_ref=feed.job_ref,
            command=complete_command,
            provider_client=provider_client,
            wait_before_retention_retry=wait_before_terminal_retention_retry,
            wait_before_redelivery=wait_before_terminal_redelivery,
            wait_before_retirement_retry=(
                wait_before_terminal_retirement_retry
            ),
        )

    if type(outcome) is not ClassifiedAnalysisFailure:
        reason = AnalysisReconciliationReason.INVALID_OUTCOME_TYPE
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        )
    failure_kind = outcome.kind
    try:
        resolved_failure = failure_policy.resolve(outcome)
    except ControllerValueError as error:
        _LOGGER.warning(
            "provider_event=analysis_failure_policy_drift "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "failure_kind=%s policy_reason=%s",
            attempt_key,
            start_receipt.execution_attempt_ref,
            failure_kind,
            error.reason,
        )
        del outcome
        reason = AnalysisReconciliationReason.FAILURE_POLICY_DRIFT
        raise FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    if resolved_failure is None:
        del outcome
        _LOGGER.warning(
            "provider_event=analysis_failure_held "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "failure_kind=%s",
            attempt_key,
            start_receipt.execution_attempt_ref,
            failure_kind,
        )
        return analysis_reconciliation(AnalysisReconciliationReason.FAILURE_HELD)

    fail_command = prepare_attempt_fail(
        execution_attempt_ref=start_receipt.execution_attempt_ref,
        failure_code=resolved_failure.failure_code,
        failure_message=resolved_failure.failure_message,
    )
    # The prepared command now owns the exact terminal bytes. Drop the semantic
    # carrier before I/O so detached delivery failures retain one representation.
    del outcome, resolved_failure
    return await _retain_and_deliver_terminal_intent(
        terminal_intents=terminal_intents,
        provider_attempt_key=attempt_key,
        job_ref=feed.job_ref,
        command=fail_command,
        provider_client=provider_client,
        wait_before_retention_retry=wait_before_terminal_retention_retry,
        wait_before_redelivery=wait_before_terminal_redelivery,
        wait_before_retirement_retry=wait_before_terminal_retirement_retry,
    )


class _JobCancellationObserved(Exception):
    """The processor has stopped after an authoritative cancellation read."""


class _AttemptObservationError(Exception):
    """Attempt observation cannot safely authorize continued local work."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


class _InvalidProcessorAnalysisOutcome(RuntimeError):
    """The processor returned outside its closed outcome vocabulary."""


async def _process_while_job_is_active(
    request: AnalysisRequest,
    *,
    implementation_ref: str,
    analysis_kind_ref: str,
    job_ref: str,
    execution_attempt_ref: str,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
    report_observation_availability: _AttemptObservationAvailability,
    wait_before_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_observation_gap_seconds: float,
    progress: _BoundAttemptProgressReporter,
) -> AnalysisRetryLoopExit:
    """Run opaque analysis only while Server A still reports an active Job.

    A successful read is required before work begins. During work, read loss is
    paced but never called cancellation; completion remains bounded by the
    processor's own contract. Any authoritative cancellation or contradictory
    Attempt fact first cancels and joins the processor, so no local task escapes
    after this function reports the backward lifecycle signal.
    """

    if (
        type(maximum_observation_gap_seconds) not in (int, float)
        or not math.isfinite(maximum_observation_gap_seconds)
        or maximum_observation_gap_seconds <= 0
    ):
        raise _AttemptObservationError("invalid_maximum_gap")
    initial_read_unavailable = False
    initial_deadline = (
        asyncio.get_running_loop().time() + maximum_observation_gap_seconds
    )
    while True:
        try:
            async with asyncio.timeout_at(initial_deadline):
                snapshot = await _read_attempt_snapshot(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
                if snapshot is None and not await wait_before_observation():
                    raise _AttemptObservationError("control_stopped")
        except TimeoutError:
            raise _AttemptObservationError("unavailable_too_long") from None
        if snapshot is not None:
            _require_active_snapshot(snapshot)
            if initial_read_unavailable and not await report_observation_availability(
                True
            ):
                raise _AttemptObservationError("control_stopped")
            break
        if not initial_read_unavailable:
            initial_read_unavailable = True
            if not await report_observation_availability(False):
                raise _AttemptObservationError("control_stopped")

    analysis = asyncio.create_task(
        _process_until_available(
            request,
            implementation_ref=implementation_ref,
            analysis_kind_ref=analysis_kind_ref,
            execution_attempt_ref=execution_attempt_ref,
            analysis_processor=analysis_processor,
            progress=progress,
            report_availability=report_analysis_availability,
            wait_before_retry=wait_before_analysis_retry,
        ),
        name="provider-analysis",
    )
    observation = asyncio.create_task(
        _observe_attempt(
            provider_client=provider_client,
            execution_attempt_ref=execution_attempt_ref,
            job_ref=job_ref,
            report_observation_availability=(
                report_observation_availability
            ),
            wait_before_observation=wait_before_observation,
            last_success_at=asyncio.get_running_loop().time(),
            maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        ),
        name="provider-attempt-observation",
    )
    try:
        done, _ = await asyncio.wait(
            {analysis, observation},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if observation in done:
            analysis_was_running = not analysis.done()
            analysis.cancel()
            analysis_failed_to_stop, owner_cancelled = await _join_after_cancel(
                analysis,
                cancellation_requested=analysis_was_running,
            )
            if owner_cancelled:
                raise asyncio.CancelledError
            if analysis_failed_to_stop:
                raise _AttemptObservationError("analysis_stop_failed")
            observed = observation.result()
            _require_active_snapshot(observed)
            raise AssertionError("active observation unexpectedly ended")
        observation_was_running = not observation.done()
        observation.cancel()
        observation_failed_to_stop, owner_cancelled = await _join_after_cancel(
            observation,
            cancellation_requested=observation_was_running,
        )
        if owner_cancelled:
            raise asyncio.CancelledError
        if observation_failed_to_stop:
            raise _AttemptObservationError("observer_stop_failed")
        return analysis.result()
    except BaseException:
        # Outer cancellation and local failures still close both owners before
        # this frame releases their request and lifecycle identities.
        analysis_was_running = not analysis.done()
        observation_was_running = not observation.done()
        analysis.cancel()
        observation.cancel()
        await _join_after_cancel(
            analysis,
            cancellation_requested=analysis_was_running,
        )
        await _join_after_cancel(
            observation,
            cancellation_requested=observation_was_running,
        )
        raise


async def _process_until_available(
    request: AnalysisRequest,
    *,
    implementation_ref: str,
    analysis_kind_ref: str,
    execution_attempt_ref: str,
    analysis_processor: ProviderAnalysisProcessor,
    progress: _BoundAttemptProgressReporter,
    report_availability: _AnalysisAvailability,
    wait_before_retry: _AnalysisRetryWait,
) -> AnalysisRetryLoopExit:
    """Repeat only when the processor explicitly authorizes re-invocation.

    A process-root callback may decline retry pacing or availability
    publication. Lifecycle control then cannot safely advance the started
    Attempt, even if the processor has just produced determinate evidence, so
    this boundary returns ``AnalysisIndeterminate`` for reconciliation.
    """

    unavailable_kind: str | None = None
    retry_count = 0
    retry_started = False

    async def report_condition_best_effort(
        condition_code: str | None,
    ) -> None:
        try:
            await progress.report_condition(condition_code)
        except _ProgressAdapterRaised:
            # Retry policy owns this observation separately from ordinary phase
            # reporting: losing it must not change the scientific outcome.
            _LOGGER.warning(
                "provider_event=progress_unconfirmed "
                "provider_attempt_key=%s execution_attempt_ref=%s "
                "condition_code=%s reason=condition_delivery_exception "
                "implementation_ref=%s analysis_kind_ref=%s",
                request.provider_attempt_key,
                execution_attempt_ref,
                (
                    "null"
                    if condition_code is None
                    else f'"{condition_code}"'
                ),
                implementation_ref,
                analysis_kind_ref,
            )

    async def return_after_recovery(
        outcome: AnalysisRetryLoopExit,
    ) -> AnalysisRetryLoopExit:
        if unavailable_kind is None:
            return outcome
        if not await report_availability(True):
            _LOGGER.warning(
                "provider_event=analysis_retry_stopped "
                "provider_attempt_key=%s execution_attempt_ref=%s "
                "unavailability_kind=%s retry_count=%s "
                "control_stage=recovery_publication "
                "implementation_ref=%s analysis_kind_ref=%s",
                request.provider_attempt_key,
                execution_attempt_ref,
                unavailable_kind,
                retry_count,
                implementation_ref,
                analysis_kind_ref,
            )
            return AnalysisIndeterminate()
        await report_condition_best_effort(None)
        _LOGGER.info(
            "provider_event=analysis_retry_recovered "
            "provider_attempt_key=%s execution_attempt_ref=%s "
            "unavailability_kind=%s retry_count=%s "
            "implementation_ref=%s analysis_kind_ref=%s",
            request.provider_attempt_key,
            execution_attempt_ref,
            unavailable_kind,
            retry_count,
            implementation_ref,
            analysis_kind_ref,
        )
        return outcome

    try:
        while True:
            outcome: object = await analysis_processor.process(
                request,
                progress=progress,
            )
            if type(outcome) not in (
                AnalysisSucceeded,
                ClassifiedAnalysisFailure,
                AnalysisIndeterminate,
                AnalysisUnavailable,
            ):
                _LOGGER.error(
                    "provider_event=analysis_outcome_invalid "
                    "provider_attempt_key=%s execution_attempt_ref=%s",
                    request.provider_attempt_key,
                    execution_attempt_ref,
                )
                raise _InvalidProcessorAnalysisOutcome
            if type(outcome) is AnalysisSucceeded:
                return await return_after_recovery(outcome)
            if type(outcome) is ClassifiedAnalysisFailure:
                return await return_after_recovery(outcome)
            if type(outcome) is AnalysisIndeterminate:
                return await return_after_recovery(outcome)
            if unavailable_kind is None:
                unavailable_kind = outcome.kind
                if not await report_availability(False):
                    _LOGGER.warning(
                        "provider_event=analysis_retry_stopped "
                        "provider_attempt_key=%s execution_attempt_ref=%s "
                        "unavailability_kind=%s retry_count=%s "
                        "control_stage=unavailable_publication "
                        "implementation_ref=%s analysis_kind_ref=%s",
                        request.provider_attempt_key,
                        execution_attempt_ref,
                        unavailable_kind,
                        retry_count,
                        implementation_ref,
                        analysis_kind_ref,
                    )
                    return AnalysisIndeterminate()
                await report_condition_best_effort(unavailable_kind)
                _LOGGER.warning(
                    "provider_event=analysis_retry_started "
                    "provider_attempt_key=%s execution_attempt_ref=%s "
                    "unavailability_kind=%s "
                    "implementation_ref=%s analysis_kind_ref=%s",
                    request.provider_attempt_key,
                    execution_attempt_ref,
                    unavailable_kind,
                    implementation_ref,
                    analysis_kind_ref,
                )
                retry_started = True
            elif unavailable_kind != outcome.kind:
                previous_kind = unavailable_kind
                unavailable_kind = outcome.kind
                await report_condition_best_effort(unavailable_kind)
                _LOGGER.warning(
                    "provider_event=analysis_retry_kind_changed "
                    "provider_attempt_key=%s execution_attempt_ref=%s "
                    "previous_unavailability_kind=%s unavailability_kind=%s "
                    "retry_count=%s implementation_ref=%s analysis_kind_ref=%s",
                    request.provider_attempt_key,
                    execution_attempt_ref,
                    previous_kind,
                    unavailable_kind,
                    retry_count,
                    implementation_ref,
                    analysis_kind_ref,
                )
            retry_count += 1
            if not await wait_before_retry():
                _LOGGER.warning(
                    "provider_event=analysis_retry_stopped "
                    "provider_attempt_key=%s execution_attempt_ref=%s "
                    "unavailability_kind=%s retry_count=%s "
                    "control_stage=retry_wait "
                    "implementation_ref=%s analysis_kind_ref=%s",
                    request.provider_attempt_key,
                    execution_attempt_ref,
                    unavailable_kind,
                    retry_count,
                    implementation_ref,
                    analysis_kind_ref,
                )
                return AnalysisIndeterminate()
    except asyncio.CancelledError:
        if retry_started:
            _LOGGER.info(
                "provider_event=analysis_retry_stopped "
                "provider_attempt_key=%s execution_attempt_ref=%s "
                "unavailability_kind=%s retry_count=%s "
                "control_stage=task_cancelled "
                "implementation_ref=%s analysis_kind_ref=%s",
                request.provider_attempt_key,
                execution_attempt_ref,
                unavailable_kind,
                retry_count,
                implementation_ref,
                analysis_kind_ref,
            )
        raise


async def _observe_attempt(
    *,
    provider_client: ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
    report_observation_availability: _AttemptObservationAvailability,
    wait_before_observation: _AttemptObservationWait,
    last_success_at: float,
    maximum_observation_gap_seconds: float,
) -> AttemptSnapshot:
    """Return the first lifecycle change within the bounded read-loss policy."""

    unavailable = False
    deadline = last_success_at + maximum_observation_gap_seconds
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                if not await wait_before_observation():
                    raise _AttemptObservationError("control_stopped")
                snapshot = await _read_attempt_snapshot(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
        except TimeoutError:
            raise _AttemptObservationError("unavailable_too_long") from None
        if snapshot is None:
            if not unavailable:
                unavailable = True
                if not await report_observation_availability(False):
                    raise _AttemptObservationError("control_stopped")
            continue
        if unavailable:
            # A terminal or cancelled snapshot ends this observer. The caller
            # must join local analysis and publish that effect before health
            # can truthfully return to ready.
            if _is_active_snapshot(snapshot):
                unavailable = False
                if not await report_observation_availability(True):
                    raise _AttemptObservationError("control_stopped")
        deadline = (
            asyncio.get_running_loop().time()
            + maximum_observation_gap_seconds
        )
        if not _is_active_snapshot(snapshot):
            return snapshot


async def _read_attempt_snapshot(
    *,
    provider_client: ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> AttemptSnapshot | None:
    try:
        outcome = await provider_client.read_execution_attempt(
            execution_attempt_ref
        )
    except Exception:
        raise _AttemptObservationError("delivery_exception") from None
    if type(outcome) is ExecutionAttemptReadUnavailable:
        return None
    if type(outcome) is ExecutionAttemptNotFound:
        raise _AttemptObservationError("attempt_not_found")
    if type(outcome) is ProviderProtocolFailure:
        raise _AttemptObservationError(f"protocol_{outcome.reason.value}")
    if type(outcome) is not bytes:
        raise _AttemptObservationError("outcome_type")
    try:
        return parse_attempt_read_response(
            outcome,
            expected_execution_attempt_ref=execution_attempt_ref,
            expected_job_ref=job_ref,
        )
    except InvalidAttemptReadResponse as exc:
        raise _AttemptObservationError(f"invalid_response_{exc.reason}") from None
    except AttemptReadResponseDrift as exc:
        raise _AttemptObservationError(f"response_drift_{exc.reason}") from None


def _is_active_snapshot(snapshot: AttemptSnapshot) -> bool:
    return (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "submitted"
    )


async def _completion_conflict_is_job_cancellation(
    *,
    provider_client: ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> bool:
    """Resolve only the authoritative cancellation race behind a conflict."""

    try:
        snapshot = await _read_attempt_snapshot(
            provider_client=provider_client,
            execution_attempt_ref=execution_attempt_ref,
            job_ref=job_ref,
        )
    except _AttemptObservationError:
        return False
    return (
        snapshot is not None
        and snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "cancelled"
    )


def _require_active_snapshot(snapshot: AttemptSnapshot) -> None:
    if _is_active_snapshot(snapshot):
        return
    if (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "cancelled"
    ):
        raise _JobCancellationObserved
    raise _AttemptObservationError(
        f"attempt_{snapshot.attempt_state}_job_{snapshot.job_state}"
    )


async def _join_after_cancel(
    task: asyncio.Task[object],
    *,
    cancellation_requested: bool,
) -> tuple[bool, bool]:
    """Join one task and report failed stop separately from owner cancellation.

    The first returned flag means a requested cancellation did not stop the
    child cleanly. The second preserves cancellation concurrently delivered to
    the owner while it was still required to join the child.
    """

    owner = asyncio.current_task()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # shield surfaces both child and owner cancellation. Keep joining;
            # the owner state below distinguishes interruption without
            # abandoning the child's cleanup.
            pass
        except Exception:
            break
    try:
        task.result()
    except asyncio.CancelledError:
        failed = False
    except Exception:
        failed = cancellation_requested
    else:
        failed = False
    owner_cancelled = owner is not None and owner.cancelling() > 0
    return failed, owner_cancelled


def _validate_selection(value: SelectedJob) -> None:
    if type(value.input_facts) is not AdmittedFeedInputFacts:
        raise ControllerValueError("input_facts_type")
    _require_analysis_kind_ref(value.analysis_kind_ref)
    if type(value.created_at) is not datetime or value.created_at.tzinfo is not UTC:
        raise ControllerValueError("created_at")


def _validate_authority(value: RunAuthority) -> None:
    if type(value.generation) is not RunGenerationIdentity:
        raise ControllerValueError("run_generation_type")
    transport_maximum = _maximum_result_bytes_for_schema(value.result_schema_id)
    if (
        type(value.maximum_result_bytes) is not int
        or value.maximum_result_bytes <= 0
        or value.maximum_result_bytes > transport_maximum
    ):
        raise ControllerValueError("maximum_result_bytes")
    if type(value.failure_policy) is not AnalysisFailurePolicy:
        raise ControllerValueError("analysis_failure_policy_type")


def _validate_analysis_request(value: AnalysisRequest) -> None:
    _require_attempt_key(value.provider_attempt_key)
    if type(value.job_input) is not VerifiedJobInput:
        raise ControllerValueError("verified_job_input_type")


def _validate_failure(value: AnalysisFailed) -> None:
    try:
        require_failure_code(value.failure_code)
        require_failure_message(value.failure_message)
    except AttemptOutcomeError:
        raise ControllerValueError("invalid_analysis_failure") from None


def _validate_classified_failure(value: ClassifiedAnalysisFailure) -> None:
    if (
        type(value.kind) is not str
        or _SAFE_CODED_REASON.fullmatch(value.kind) is None
    ):
        raise ControllerValueError("invalid_classified_analysis_failure")
    try:
        if value.reported_message is not None:
            require_failure_message(value.reported_message)
    except AttemptOutcomeError:
        raise ControllerValueError("invalid_classified_analysis_failure") from None


def _validate_failure_rule(value: AnalysisFailureRule) -> None:
    if (
        type(value.kind) is not str
        or _SAFE_CODED_REASON.fullmatch(value.kind) is None
    ):
        raise ControllerValueError("invalid_analysis_failure_rule")
    if value.publication is not None and type(value.publication) not in {
        AnalysisFailed,
        ReportedFailurePublication,
    }:
        raise ControllerValueError("invalid_analysis_failure_publication")


def _validate_failure_policy(value: AnalysisFailurePolicy) -> None:
    if type(value.rules) is not tuple:
        raise ControllerValueError("analysis_failure_policy_type")
    if not value.rules or any(
        type(rule) is not AnalysisFailureRule for rule in value.rules
    ):
        raise ControllerValueError("analysis_failure_policy_rules")
    kinds = [rule.kind for rule in value.rules]
    if len(kinds) != len(set(kinds)):
        raise ControllerValueError("analysis_failure_policy_duplicate_kind")


def _validate_success(value: AnalysisSucceeded) -> None:
    _maximum_result_bytes_for_schema(value.result_schema_id)
    if type(value.canonical_result) is not bytes or not value.canonical_result:
        raise ControllerValueError("invalid_analysis_result")


def _validate_analysis_unavailability(value: AnalysisUnavailable) -> None:
    if not is_attempt_progress_condition_code(value.kind):
        raise ControllerValueError("invalid_analysis_unavailability")


def _maximum_result_bytes_for_schema(value: object) -> int:
    """Validate the schema identity before exposing transport capacity."""

    try:
        require_result_schema_id(value)
    except AttemptOutcomeError:
        raise ControllerValueError("result_schema_id") from None
    return MAX_CANONICAL_RESULT_BYTES


def _validate_terminal_evidence_fields(value: object) -> None:
    _require_attempt_key(value.provider_attempt_key)
    _require_execution_attempt_ref(value.execution_attempt_ref)
    if not is_sha256_fingerprint(value.terminal_command_sha256):
        raise ControllerValueError("terminal_command_sha256")


def _require_attempt_key(value: object) -> None:
    if not is_bounded_provider_attempt_key(value):
        raise ControllerValueError("provider_attempt_key")


def _require_execution_attempt_ref(value: object) -> None:
    if not is_execution_attempt_ref(value):
        raise ControllerValueError("execution_attempt_ref")


def _require_analysis_kind_ref(value: object) -> None:
    if not is_analysis_kind_ref(value):
        raise ControllerValueError("analysis_kind_ref")
