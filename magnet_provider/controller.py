"""One selected Job through the provider lifecycle, without model semantics."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
import logging
import re
from typing import Protocol, TypeAlias, TypeVar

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
    ValidatedCompleteResponse,
    MAX_CANONICAL_RESULT_BYTES,
    require_result_schema_id,
    parse_attempt_complete_response,
    parse_attempt_fail_response,
    prepare_attempt_complete,
    prepare_attempt_fail,
    require_failure_code,
    require_failure_message,
)
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
    InvalidProgressResponse,
    PreparedAttemptProgress,
    ProgressResponseDrift,
    parse_attempt_progress_response,
    prepare_attempt_progress,
)
from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    InvalidStartResponse,
    PreparedAttemptStart,
    StartDisposition,
    StartResponseDrift,
    ValidatedStartResponse,
    is_execution_attempt_ref,
    parse_attempt_start_response,
    prepare_attempt_start,
)
from magnet_provider.job_input import (
    AdmittedFeedInputFacts,
    JobInputError,
    VerifiedCanonicalJobInput,
    parse_job_input_read_response,
)
from magnet_provider.run_generation import (
    RunGenerationIdentity,
    run_generation_admits,
    run_generation_fingerprint,
)


_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_SELECTION_REASONS = {"analysis_kind_mismatch", "created_at_outside_generation"}
_STALE_STAGES = {"input_read", "start"}
_FAIL_DRIFT_REASONS = {
    "execution_attempt_ref_mismatch",
    "failure_code_mismatch",
    "failure_message_mismatch",
}
_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)
_LOGGER = logging.getLogger(__name__)
_ProviderDelivery = TypeVar("_ProviderDelivery")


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
class AnalysisFailed:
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
    pass


@dataclass(frozen=True, slots=True)
class AnalysisOutputExpectation:
    result_schema_id: str
    maximum_result_bytes: int
    allowed_failure_codes: frozenset[str]

    def __post_init__(self) -> None:
        _validate_output_expectation(self)


@dataclass(frozen=True, slots=True)
class RunAuthority:
    generation: RunGenerationIdentity
    output_expectation: AnalysisOutputExpectation

    def __post_init__(self) -> None:
        _validate_authority(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunOneDeliveryPolicy:
    maximum_input_read_deliveries: int
    maximum_start_deliveries: int
    maximum_terminal_deliveries: int

    def __post_init__(self) -> None:
        _validate_delivery_policy(self)


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    provider_attempt_key: str
    job_input: VerifiedCanonicalJobInput

    def __post_init__(self) -> None:
        _validate_analysis_request(self)


@dataclass(frozen=True, slots=True)
class ExistingInProgress:
    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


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
    reason: str

    def __post_init__(self) -> None:
        if type(self.reason) is not str or self.reason not in _SELECTION_REASONS:
            raise ControllerValueError("selection_reason")


@dataclass(frozen=True, slots=True)
class StaleSelection:
    stage: str

    def __post_init__(self) -> None:
        if type(self.stage) is not str or self.stage not in _STALE_STAGES:
            raise ControllerValueError("stale_stage")


@dataclass(frozen=True, slots=True)
class InputReadUnavailable:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class AnalysisProcessorUnavailable:
    """The processor could not become ready before attempt admission."""

    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class StartConflict:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class StartNotDelivered:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class StartReconciliationNeeded:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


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

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise ControllerValueError("terminal_reconciliation_reason")
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailReconciliationNeeded:
    reason: TerminalReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise ControllerValueError("terminal_reconciliation_reason")
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True)
class AnalysisReconciliationNeeded:
    provider_attempt_key: str
    execution_attempt_ref: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)


@dataclass(frozen=True, slots=True)
class InvalidStartResponseEvidence:
    provider_attempt_key: str

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)


@dataclass(frozen=True, slots=True)
class DriftingStartResponseEvidence:
    provider_attempt_key: str
    response: ValidatedStartResponse

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        if type(self.response) is not ValidatedStartResponse:
            raise ControllerValueError("validated_start_response_type")


@dataclass(frozen=True, slots=True)
class InvalidFailResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True)
class InvalidCompleteResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _validate_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True)
class DriftingCompleteResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    response: ValidatedCompleteResponse

    def __post_init__(self) -> None:
        _validate_terminal_evidence_fields(self)
        if type(self.response) is not ValidatedCompleteResponse:
            raise ControllerValueError("validated_complete_response_type")


@dataclass(frozen=True, slots=True)
class DriftingFailResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        if type(self.reason) is not str or self.reason not in _FAIL_DRIFT_REASONS:
            raise ControllerValueError("fail_drift_reason")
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


class ProviderProtocolFailureReason(Enum):
    INVALID_SUCCESS_ENVELOPE = "invalid_success_envelope"
    BAD_REQUEST = "bad_request"
    AUTHENTICATION_FAILED = "authentication_failed"
    AUTHORIZATION_DENIED = "authorization_denied"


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
class ExecutionAttemptConflict:
    """The requested attempt mutation conflicts with Server A's committed facts."""


class ProviderProtocolClient(Protocol):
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
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ): ...

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ): ...


class ProviderAnalysisProcessor(Protocol):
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
    ) -> AnalysisSucceeded | AnalysisFailed | AnalysisIndeterminate:
        """Analyze one admitted request while reporting capability-neutral phases."""

        ...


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

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=self.execution_attempt_ref,
            phase=phase,
        )
        adapter_failed = False
        try:
            delivery = await self.provider_client.report_attempt_progress(command)
        except Exception:
            adapter_failed = True
        # Raise outside the adapter handler so private remote detail cannot
        # survive as this boundary failure's exception context.
        if adapter_failed:
            raise _ProgressReportingError
        if type(delivery) is bytes:
            try:
                parse_attempt_progress_response(delivery, command=command)
            except InvalidProgressResponse as exc:
                reason = f"invalid_response:{exc.reason}"
            except ProgressResponseDrift as exc:
                reason = f"response_drift:{exc.reason}"
            else:
                _LOGGER.info(
                    "provider_event=progress_confirmed "
                    "provider_attempt_key=%s execution_attempt_ref=%s phase=%s",
                    self.provider_attempt_key,
                    self.execution_attempt_ref,
                    phase.value,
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
            "provider_attempt_key=%s execution_attempt_ref=%s phase=%s reason=%s",
            self.provider_attempt_key,
            self.execution_attempt_ref,
            phase.value,
            reason,
        )


class _ProgressReportingError(RuntimeError):
    """The injected provider effect raised or returned outside its contract."""


async def _deliver_mutation(
    delivery: Callable[
        [],
        Awaitable[
            _ProviderDelivery
            | ExecutionAttemptUnavailable
            | ProviderProtocolFailure
        ],
    ],
    *,
    maximum_deliveries: int,
) -> tuple[
    _ProviderDelivery | ExecutionAttemptUnavailable | ProviderProtocolFailure,
    ExecutionAttemptCommitCertainty,
]:
    """Redeliver one immutable command and retain prior commit uncertainty."""

    prior_certainty = ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
    for delivery_index in range(maximum_deliveries):
        outcome = await delivery()
        if type(outcome) is not ExecutionAttemptUnavailable:
            return outcome, prior_certainty
        combined_certainty = prior_certainty
        if (
            outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            combined_certainty = ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        if delivery_index + 1 == maximum_deliveries:
            # Return the accumulated fact, not merely the final delivery's
            # certainty: one ambiguous mutation can never become uncommitted.
            return ExecutionAttemptUnavailable(combined_certainty), prior_certainty
        prior_certainty = combined_certainty
    raise AssertionError("positive maximum_deliveries was not enforced")


def _terminal_delivery_reconciliation_reason(
    outcome: (
        ExecutionAttemptUnavailable
        | ExecutionAttemptNotFound
        | ExecutionAttemptConflict
    ),
    *,
    prior_commit_certainty: ExecutionAttemptCommitCertainty,
) -> TerminalReconciliationReason:
    """Classify terminal delivery facts without erasing prior ambiguity."""

    if type(outcome) is ExecutionAttemptUnavailable:
        return (
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            if outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
        )
    if type(outcome) is ExecutionAttemptNotFound:
        return (
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            if prior_commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            else TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
        )
    if type(outcome) is ExecutionAttemptConflict:
        return TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    raise AssertionError("terminal delivery fact type was not closed")


async def run_one(
    selection: SelectedJob,
    *,
    authority: RunAuthority,
    delivery_policy: RunOneDeliveryPolicy,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
) -> (
    AttemptCompleteReceipt
    | AttemptFailReceipt
    | ExistingInProgress
    | ExistingTerminal
    | SelectionNotAdmitted
    | StaleSelection
    | InputReadUnavailable
    | AnalysisProcessorUnavailable
    | StartConflict
    | StartNotDelivered
    | StartReconciliationNeeded
    | CompleteReconciliationNeeded
    | FailReconciliationNeeded
    | AnalysisReconciliationNeeded
):
    """Run one admitted Job through bounded Server A lifecycle deliveries."""

    if type(selection) is not SelectedJob:
        raise FatalRunError("selection_type")
    if type(authority) is not RunAuthority:
        raise FatalRunError("authority_type")
    if type(delivery_policy) is not RunOneDeliveryPolicy:
        raise FatalRunError("delivery_policy_type")

    feed = selection.input_facts
    selected_analysis_kind = selection.analysis_kind_ref
    generation = authority.generation
    provider_ref = generation.provider_ref
    analysis_kind_ref = generation.analysis_kind_ref
    # This hash compresses the frozen generation for attempt identity; it is
    # not an independently configurable authority fact. Deriving it at the sole
    # consumer prevents composition from supplying two versions of one truth.
    generation_fingerprint = run_generation_fingerprint(generation)
    result_schema_id = authority.output_expectation.result_schema_id
    maximum_result_bytes = authority.output_expectation.maximum_result_bytes
    allowed_failure_codes = authority.output_expectation.allowed_failure_codes
    maximum_input_read_deliveries = (
        delivery_policy.maximum_input_read_deliveries
    )
    maximum_start_deliveries = delivery_policy.maximum_start_deliveries
    maximum_terminal_deliveries = delivery_policy.maximum_terminal_deliveries
    if not run_generation_admits(generation, created_at=selection.created_at):
        return SelectionNotAdmitted("created_at_outside_generation")
    if selected_analysis_kind != analysis_kind_ref:
        return SelectionNotAdmitted("analysis_kind_mismatch")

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
    # Reads cannot commit lifecycle state, so a later authoritative outcome
    # resolves earlier unavailability without mutation-ambiguity history.
    for delivery_index in range(maximum_input_read_deliveries):
        fatal_input_exception: FatalRunError | None = None
        try:
            input_read_outcome = await provider_client.read_job_input(
                job_ref=feed.job_ref,
                analysis_kind_ref=analysis_kind_ref,
            )
        except Exception:
            fatal_input_exception = FatalRunError(
                "provider_input_delivery_exception"
            )
        # Raise outside the adapter handler so a private read traceback cannot
        # become context for the data-free controller fault.
        if fatal_input_exception is not None:
            del analysis_processor, provider_client
            raise fatal_input_exception from None
        if type(input_read_outcome) is ProviderProtocolFailure:
            fatal_input_delivery = FatalRunError(
                f"provider_input_delivery:{input_read_outcome.reason.value}"
            )
            del analysis_processor, provider_client
            raise fatal_input_delivery from None
        if type(input_read_outcome) is not JobInputReadUnavailable:
            break
        if delivery_index + 1 == maximum_input_read_deliveries:
            return InputReadUnavailable(attempt_key)
    if type(input_read_outcome) is ProviderJobNotFound:
        return StaleSelection("input_read")
    fatal_input_error: FatalRunError | None = None
    try:
        job_input = parse_job_input_read_response(input_read_outcome, feed=feed)
    except JobInputError as exc:
        fatal_input_error = FatalRunError(
            f"invalid_job_input_response:{exc.reason}"
        )
    # Raise after leaving the parser handler so its raw input-bearing frame is
    # not retained as exception context.
    if fatal_input_error is not None:
        del analysis_processor, provider_client, input_read_outcome
        raise fatal_input_error
    del input_read_outcome

    fatal_readiness_error: FatalRunError | None = None
    try:
        processor_ready = await analysis_processor.ensure_ready()
    except Exception:
        fatal_readiness_error = FatalRunError(
            "analysis_processor_readiness_exception"
        )
    # Readiness is the last reversible gate before the start mutation. Keep it
    # inside the lifecycle owner so no caller can attach too early or begin an
    # attempt before its analysis capability is available.
    if fatal_readiness_error is not None:
        del analysis_processor, provider_client, job_input
        raise fatal_readiness_error from None
    if type(processor_ready) is not bool:
        del analysis_processor, provider_client, job_input, processor_ready
        raise FatalRunError("analysis_processor_readiness_result")
    if not processor_ready:
        return AnalysisProcessorUnavailable(attempt_key)

    start_command = prepare_attempt_start(
        job_ref=feed.job_ref,
        provider_ref=provider_ref,
        provider_attempt_key=attempt_key,
    )
    # Retain one logical command across retries. A concrete adapter may refresh
    # per-delivery authentication, but it must not rebuild or alter these bytes.
    fatal_start_exception: FatalRunError | None = None
    try:
        start_outcome, prior_start_certainty = await _deliver_mutation(
            lambda: provider_client.start_attempt(start_command),
            maximum_deliveries=maximum_start_deliveries,
        )
    except Exception:
        fatal_start_exception = FatalRunError(
            "provider_start_delivery_exception",
            reconciliation=StartReconciliationNeeded(attempt_key),
        )
    # Raise after leaving the adapter handler so a private transport traceback
    # cannot become context for the durable reconciliation fact.
    if fatal_start_exception is not None:
        del analysis_processor, provider_client, job_input, start_command
        raise fatal_start_exception from None
    if type(start_outcome) is ProviderProtocolFailure:
        start_reconciliation = None
        if (
            start_outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            start_reconciliation = InvalidStartResponseEvidence(attempt_key)
        elif (
            prior_start_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            start_reconciliation = StartReconciliationNeeded(attempt_key)
        fatal_start_delivery = FatalRunError(
            f"provider_start_delivery:{start_outcome.reason.value}",
            reconciliation=start_reconciliation,
        )
        del analysis_processor, provider_client, job_input, start_command
        raise fatal_start_delivery from None
    if type(start_outcome) is ExecutionAttemptUnavailable:
        if (
            start_outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            return StartReconciliationNeeded(attempt_key)
        return StartNotDelivered(attempt_key)
    if type(start_outcome) is ProviderJobNotFound:
        return StaleSelection("start")
    if type(start_outcome) is ExecutionAttemptConflict:
        return StartConflict(attempt_key)
    fatal_start_error: FatalRunError | None = None
    try:
        start_receipt = parse_attempt_start_response(
            start_outcome,
            command=start_command,
            expected_analysis_kind_ref=analysis_kind_ref,
        )
    except InvalidStartResponse as exc:
        fatal_start_error = FatalRunError(
            f"invalid_start_response:{exc.reason}",
            reconciliation=InvalidStartResponseEvidence(attempt_key),
        )
    except StartResponseDrift as exc:
        fatal_start_error = FatalRunError(
            f"drifting_start_response:{exc.reason}",
            reconciliation=DriftingStartResponseEvidence(attempt_key, exc.response),
        )
    # Raise outside the parser exception handler. Otherwise __context__ can
    # retain its traceback frame, including the raw response bytes.
    if fatal_start_error is not None:
        del analysis_processor, provider_client, job_input, start_outcome
        raise fatal_start_error
    del start_outcome
    if start_receipt.disposition is StartDisposition.REPLAYED_IN_PROGRESS:
        return ExistingInProgress(
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
        )
    if start_receipt.disposition is not StartDisposition.FRESH_IN_PROGRESS:
        return ExistingTerminal(start_receipt)

    _LOGGER.info(
        "provider_event=attempt_started job_ref=%s provider_attempt_key=%s "
        "execution_attempt_ref=%s",
        feed.job_ref,
        attempt_key,
        start_receipt.execution_attempt_ref,
    )

    request = AnalysisRequest(provider_attempt_key=attempt_key, job_input=job_input)
    analysis_reconciliation = AnalysisReconciliationNeeded(
        provider_attempt_key=attempt_key,
        execution_attempt_ref=start_receipt.execution_attempt_ref,
    )
    fatal_processor_error: FatalRunError | None = None
    try:
        # Attempt identity and the observational effect exist only after fresh
        # admission. Passing them separately keeps AnalysisRequest as verified
        # model input rather than a mixed data-and-effects carrier.
        outcome = await analysis_processor.process(
            request,
            progress=_BoundAttemptProgressReporter(
                provider_client=provider_client,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
            ),
        )
    except _ProgressReportingError:
        fatal_processor_error = FatalRunError(
            "progress_reporting_failure",
            reconciliation=analysis_reconciliation,
        )
    except Exception:
        fatal_processor_error = FatalRunError(
            "analysis_processor_exception",
            reconciliation=analysis_reconciliation,
        )
    # Raise outside the processor handler so neither its exception nor its
    # input-bearing traceback becomes context for the durable controller fault.
    if fatal_processor_error is not None:
        del analysis_processor, request, job_input, provider_client
        raise fatal_processor_error from None
    # The processor has released request-local ownership. Later policy errors
    # must not retain verified private input or its outcome through this frame.
    del analysis_processor, request, job_input
    if type(outcome) is AnalysisIndeterminate:
        return analysis_reconciliation
    if type(outcome) is AnalysisSucceeded:
        if outcome.result_schema_id != result_schema_id:
            fatal_analysis_error = FatalRunError(
                "analysis_result_schema_not_allowed",
                reconciliation=analysis_reconciliation,
            )
            del outcome
            raise fatal_analysis_error
        if len(outcome.canonical_result) > maximum_result_bytes:
            fatal_analysis_error = FatalRunError(
                "analysis_result_too_large",
                reconciliation=analysis_reconciliation,
            )
            del outcome
            raise fatal_analysis_error

        # Authority already proved this schema/size pair fits the exact
        # envelope. Rejection here is an internal invariant failure, not a
        # processor result that can honestly be projected as a run outcome.
        complete_command = prepare_attempt_complete(
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            result_schema_id=outcome.result_schema_id,
            canonical_result=outcome.canonical_result,
        )
        terminal_command_sha256 = (
            "sha256:" + sha256(complete_command.canonical_body).hexdigest()
        )
        del outcome, allowed_failure_codes

        fatal_complete_exception: FatalRunError | None = None
        try:
            complete_outcome, prior_terminal_certainty = await _deliver_mutation(
                lambda: provider_client.complete_attempt(complete_command),
                maximum_deliveries=maximum_terminal_deliveries,
            )
        except Exception:
            fatal_complete_exception = FatalRunError(
                "provider_complete_delivery_exception",
                reconciliation=CompleteReconciliationNeeded(
                    reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=start_receipt.execution_attempt_ref,
                    terminal_command_sha256=terminal_command_sha256,
                ),
            )
        # An adapter exception cannot prove whether the prepared command
        # committed; retain only its identity after leaving the handler.
        if fatal_complete_exception is not None:
            del provider_client, complete_command
            raise fatal_complete_exception from None
        if type(complete_outcome) is ProviderProtocolFailure:
            complete_reconciliation = None
            if (
                complete_outcome.commit_certainty
                is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ):
                complete_reconciliation = InvalidCompleteResponseEvidence(
                    attempt_key,
                    start_receipt.execution_attempt_ref,
                    terminal_command_sha256,
                )
            elif (
                prior_terminal_certainty
                is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ):
                complete_reconciliation = CompleteReconciliationNeeded(
                    reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=start_receipt.execution_attempt_ref,
                    terminal_command_sha256=terminal_command_sha256,
                )
            fatal_complete_delivery = FatalRunError(
                f"provider_complete_delivery:{complete_outcome.reason.value}",
                reconciliation=complete_reconciliation,
            )
            del provider_client, complete_command
            raise fatal_complete_delivery from None
        if type(complete_outcome) in (
            ExecutionAttemptUnavailable,
            ExecutionAttemptNotFound,
            ExecutionAttemptConflict,
        ):
            terminal_reason = _terminal_delivery_reconciliation_reason(
                complete_outcome,
                prior_commit_certainty=prior_terminal_certainty,
            )
            # Reconciliation retains only the command digest, never the
            # prepared result body.
            del provider_client, complete_outcome, complete_command
            return CompleteReconciliationNeeded(
                reason=terminal_reason,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
        del provider_client
        fatal_complete_error: FatalRunError | None = None
        try:
            complete_receipt = parse_attempt_complete_response(
                complete_outcome,
                command=complete_command,
            )
        except InvalidCompleteResponse as exc:
            fatal_complete_error = FatalRunError(
                f"invalid_complete_response:{exc.reason}",
                reconciliation=InvalidCompleteResponseEvidence(
                    attempt_key,
                    start_receipt.execution_attempt_ref,
                    terminal_command_sha256,
                ),
            )
        except CompleteResponseDrift as exc:
            fatal_complete_error = FatalRunError(
                f"drifting_complete_response:{exc.reason}",
                reconciliation=DriftingCompleteResponseEvidence(
                    attempt_key,
                    start_receipt.execution_attempt_ref,
                    terminal_command_sha256,
                    exc.response,
                ),
            )
        if fatal_complete_error is not None:
            del complete_outcome, complete_command
            raise fatal_complete_error
        del complete_outcome, complete_command
        _LOGGER.info(
            "provider_event=attempt_completed provider_attempt_key=%s "
            "execution_attempt_ref=%s analysis_result_ref=%s replayed=%s",
            attempt_key,
            complete_receipt.execution_attempt_ref,
            complete_receipt.analysis_result_ref,
            "true" if complete_receipt.replayed else "false",
        )
        return complete_receipt

    if type(outcome) is not AnalysisFailed:
        fatal_analysis_error = FatalRunError(
            "analysis_outcome_type",
            reconciliation=analysis_reconciliation,
        )
        del outcome
        raise fatal_analysis_error
    failure_code = outcome.failure_code
    failure_message = outcome.failure_message
    if failure_code not in allowed_failure_codes:
        fatal_analysis_error = FatalRunError(
            "analysis_failure_code_not_allowed",
            reconciliation=analysis_reconciliation,
        )
        del outcome, failure_code, failure_message
        raise fatal_analysis_error
    del allowed_failure_codes

    fail_command = prepare_attempt_fail(
        execution_attempt_ref=start_receipt.execution_attempt_ref,
        failure_code=failure_code,
        failure_message=failure_message,
    )
    terminal_command_sha256 = (
        "sha256:" + sha256(fail_command.canonical_body).hexdigest()
    )
    fatal_fail_exception: FatalRunError | None = None
    try:
        fail_outcome, prior_terminal_certainty = await _deliver_mutation(
            lambda: provider_client.fail_attempt(fail_command),
            maximum_deliveries=maximum_terminal_deliveries,
        )
    except Exception:
        fatal_fail_exception = FatalRunError(
            "provider_fail_delivery_exception",
            reconciliation=FailReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            ),
        )
    # The same commit-possible rule applies symmetrically to failure delivery.
    if fatal_fail_exception is not None:
        del provider_client, fail_command
        del outcome, failure_code, failure_message
        raise fatal_fail_exception from None
    if type(fail_outcome) is ProviderProtocolFailure:
        fail_reconciliation = None
        if (
            fail_outcome.commit_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            fail_reconciliation = InvalidFailResponseEvidence(
                attempt_key,
                start_receipt.execution_attempt_ref,
                terminal_command_sha256,
            )
        elif (
            prior_terminal_certainty
            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            fail_reconciliation = FailReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
        fatal_fail_delivery = FatalRunError(
            f"provider_fail_delivery:{fail_outcome.reason.value}",
            reconciliation=fail_reconciliation,
        )
        del provider_client, fail_command
        del outcome, failure_code, failure_message
        raise fatal_fail_delivery from None
    if type(fail_outcome) in (
        ExecutionAttemptUnavailable,
        ExecutionAttemptNotFound,
        ExecutionAttemptConflict,
    ):
        terminal_reason = _terminal_delivery_reconciliation_reason(
            fail_outcome,
            prior_commit_certainty=prior_terminal_certainty,
        )
        # Reconciliation retains only the command digest, never the prepared
        # failure body.
        del provider_client, fail_outcome, fail_command
        del outcome, failure_code, failure_message
        return FailReconciliationNeeded(
            reason=terminal_reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        )
    del provider_client
    fatal_fail_error: FatalRunError | None = None
    try:
        fail_receipt = parse_attempt_fail_response(fail_outcome, command=fail_command)
    except InvalidFailResponse as exc:
        fatal_fail_error = FatalRunError(
            f"invalid_fail_response:{exc.reason}",
            reconciliation=InvalidFailResponseEvidence(
                attempt_key,
                start_receipt.execution_attempt_ref,
                terminal_command_sha256,
            ),
        )
    except FailResponseDrift as exc:
        fatal_fail_error = FatalRunError(
            f"drifting_fail_response:{exc.reason}",
            reconciliation=DriftingFailResponseEvidence(
                exc.reason,
                attempt_key,
                start_receipt.execution_attempt_ref,
                terminal_command_sha256,
            ),
        )
    if fatal_fail_error is not None:
        del fail_outcome, fail_command, outcome, failure_code, failure_message
        raise fatal_fail_error
    _LOGGER.info(
        "provider_event=attempt_failed provider_attempt_key=%s "
        "execution_attempt_ref=%s failure_code=%s replayed=%s",
        attempt_key,
        fail_receipt.execution_attempt_ref,
        failure_code,
        "true" if fail_receipt.replayed else "false",
    )
    del fail_outcome, fail_command, outcome, failure_code, failure_message
    return fail_receipt


def _validate_selection(value: object) -> None:
    if type(value) is not SelectedJob:
        raise ControllerValueError("selection_type")
    if type(value.input_facts) is not AdmittedFeedInputFacts:
        raise ControllerValueError("input_facts_type")
    _require_analysis_kind_ref(value.analysis_kind_ref)
    if type(value.created_at) is not datetime or value.created_at.tzinfo is not UTC:
        raise ControllerValueError("created_at")


def _validate_authority(value: object) -> None:
    if type(value) is not RunAuthority:
        raise ControllerValueError("authority_type")
    if type(value.generation) is not RunGenerationIdentity:
        raise ControllerValueError("run_generation_type")
    if type(value.output_expectation) is not AnalysisOutputExpectation:
        raise ControllerValueError("output_expectation_type")


def _validate_delivery_policy(value: object) -> None:
    if type(value) is not RunOneDeliveryPolicy:
        raise ControllerValueError("delivery_policy_type")
    if (
        type(value.maximum_input_read_deliveries) is not int
        or value.maximum_input_read_deliveries < 1
    ):
        raise ControllerValueError("maximum_input_read_deliveries")
    if (
        type(value.maximum_start_deliveries) is not int
        or value.maximum_start_deliveries < 1
    ):
        raise ControllerValueError("maximum_start_deliveries")
    if (
        type(value.maximum_terminal_deliveries) is not int
        or value.maximum_terminal_deliveries < 1
    ):
        raise ControllerValueError("maximum_terminal_deliveries")


def _validate_output_expectation(value: object) -> None:
    if type(value) is not AnalysisOutputExpectation:
        raise ControllerValueError("output_expectation_type")
    transport_maximum = _maximum_result_bytes_for_schema(value.result_schema_id)
    if (
        type(value.maximum_result_bytes) is not int
        or value.maximum_result_bytes <= 0
        or value.maximum_result_bytes > transport_maximum
    ):
        raise ControllerValueError("maximum_result_bytes")
    if type(value.allowed_failure_codes) is not frozenset:
        raise ControllerValueError("allowed_failure_codes")
    for failure_code in value.allowed_failure_codes:
        try:
            require_failure_code(failure_code)
        except AttemptOutcomeError:
            raise ControllerValueError("allowed_failure_codes") from None


def _validate_analysis_request(value: object) -> None:
    if type(value) is not AnalysisRequest:
        raise ControllerValueError("analysis_request_type")
    _require_attempt_key(value.provider_attempt_key)
    if type(value.job_input) is not VerifiedCanonicalJobInput:
        raise ControllerValueError("verified_job_input_type")


def _validate_failure(value: object) -> None:
    if type(value) is not AnalysisFailed:
        raise ControllerValueError("analysis_failure_type")
    try:
        require_failure_code(value.failure_code)
        require_failure_message(value.failure_message)
    except AttemptOutcomeError:
        raise ControllerValueError("invalid_analysis_failure") from None


def _validate_success(value: object) -> None:
    if type(value) is not AnalysisSucceeded:
        raise ControllerValueError("analysis_success_type")
    _maximum_result_bytes_for_schema(value.result_schema_id)
    if type(value.canonical_result) is not bytes or not value.canonical_result:
        raise ControllerValueError("invalid_analysis_result")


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
    if (
        type(value.terminal_command_sha256) is not str
        or _FINGERPRINT.fullmatch(value.terminal_command_sha256) is None
    ):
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
