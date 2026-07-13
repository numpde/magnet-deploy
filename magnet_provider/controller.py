"""One selected Job through the provider lifecycle, without model semantics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
from hmac import compare_digest
import re
from typing import Protocol

from magnet_provider.attempt_identity import provider_attempt_key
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
    maximum_complete_result_bytes,
    parse_attempt_complete_response,
    parse_attempt_fail_response,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.attempt_start import (
    AttemptStartError,
    AttemptStartReceipt,
    InvalidStartResponse,
    PreparedAttemptStart,
    StartDisposition,
    StartResponseDrift,
    ValidatedStartResponse,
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
    MAX_ANALYSIS_KIND_REF_BYTES,
    RunGenerationIdentity,
    bind_run_generation,
    run_generation_fingerprint,
)


_ATTEMPT_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_EXECUTION_ATTEMPT_REF = re.compile(
    r"execution_attempt:sha256:[0-9a-f]{64}",
    re.ASCII,
)
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_TERMINAL_VALIDATION_EXECUTION_REF = "execution_attempt:sha256:" + "0" * 64
_SELECTION_REASONS = {"analysis_kind_mismatch", "created_at_outside_generation"}
_STALE_STAGES = {"input_read", "start"}
_FAIL_DRIFT_REASONS = {
    "execution_attempt_ref_mismatch",
    "failure_code_mismatch",
    "failure_message_mismatch",
}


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
        feed, _, _ = _snapshot_selection(self)
        object.__setattr__(self, "input_facts", feed)


@dataclass(frozen=True, slots=True)
class AnalysisFailed:
    failure_code: str
    failure_message: str

    def __post_init__(self) -> None:
        _snapshot_failure(self)


@dataclass(frozen=True, slots=True)
class AnalysisSucceeded:
    result_schema_id: str
    canonical_result: bytes

    def __post_init__(self) -> None:
        _snapshot_success(self)


@dataclass(frozen=True, slots=True)
class AnalysisIndeterminate:
    pass


@dataclass(frozen=True, slots=True)
class AnalysisOutputExpectation:
    result_schema_id: str
    maximum_result_bytes: int
    allowed_failures: frozenset[AnalysisFailed]

    def __post_init__(self) -> None:
        result_schema_id, maximum_result_bytes, failure_pairs = (
            _snapshot_output_expectation(self)
        )
        # Own fresh nested values: frozen dataclasses can still be forged via
        # object.__setattr__, so policy must not share caller-owned fake state.
        object.__setattr__(
            self,
            "allowed_failures",
            frozenset(AnalysisFailed(*pair) for pair in failure_pairs),
        )


@dataclass(frozen=True, slots=True)
class RunAuthority:
    generation: RunGenerationIdentity
    generation_fingerprint: str
    output_expectation: AnalysisOutputExpectation

    def __post_init__(self) -> None:
        generation, fingerprint, output_expectation = _snapshot_authority_fields(self)
        try:
            measured = run_generation_fingerprint(generation)
        except (TypeError, ValueError):
            raise ControllerValueError("invalid_run_generation") from None
        if not compare_digest(measured, fingerprint):
            raise ControllerValueError("run_generation_fingerprint_mismatch")
        result_schema_id, maximum_result_bytes, failure_pairs = output_expectation
        object.__setattr__(
            self,
            "output_expectation",
            AnalysisOutputExpectation(
                result_schema_id=result_schema_id,
                maximum_result_bytes=maximum_result_bytes,
                allowed_failures=frozenset(
                    AnalysisFailed(*pair) for pair in failure_pairs
                ),
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RunOneDeliveryPolicy:
    maximum_input_read_deliveries: int
    maximum_start_deliveries: int
    maximum_terminal_deliveries: int

    def __post_init__(self) -> None:
        _snapshot_delivery_policy(self)


@dataclass(frozen=True, slots=True)
class AnalysisProcessorIdentity:
    analysis_kind_ref: str
    provider_release_fingerprint: str

    def __post_init__(self) -> None:
        _snapshot_processor_identity(self)


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    provider_attempt_key: str
    job_input: VerifiedCanonicalJobInput

    def __post_init__(self) -> None:
        _, job_input = _snapshot_analysis_request(self)
        object.__setattr__(self, "job_input", job_input)


@dataclass(frozen=True, slots=True)
class Submitted:
    receipt: AttemptCompleteReceipt | AttemptFailReceipt

    def __post_init__(self) -> None:
        object.__setattr__(self, "receipt", _snapshot_terminal_receipt(self.receipt))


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
        receipt = _snapshot_start_receipt(self.start_receipt)
        if receipt.disposition not in {
            StartDisposition.REPLAYED_SUCCEEDED,
            StartDisposition.REPLAYED_FAILED,
        }:
            raise ControllerValueError("existing_terminal_receipt")
        object.__setattr__(self, "start_receipt", receipt)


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
        _snapshot_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailReconciliationNeeded:
    reason: TerminalReconciliationReason
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        if type(self.reason) is not TerminalReconciliationReason:
            raise ControllerValueError("terminal_reconciliation_reason")
        _snapshot_terminal_evidence_fields(self)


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
        object.__setattr__(self, "response", _snapshot_start_response(self.response))


@dataclass(frozen=True, slots=True)
class InvalidFailResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _snapshot_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True)
class InvalidCompleteResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        _snapshot_terminal_evidence_fields(self)


@dataclass(frozen=True, slots=True)
class DriftingCompleteResponseEvidence:
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    response: ValidatedCompleteResponse

    def __post_init__(self) -> None:
        _snapshot_terminal_evidence_fields(self)
        object.__setattr__(
            self,
            "response",
            _snapshot_complete_response(self.response),
        )


@dataclass(frozen=True, slots=True)
class DriftingFailResponseEvidence:
    reason: str
    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str

    def __post_init__(self) -> None:
        if type(self.reason) is not str or self.reason not in _FAIL_DRIFT_REASONS:
            raise ControllerValueError("fail_drift_reason")
        _snapshot_terminal_evidence_fields(self)


class FatalRunError(RuntimeError):
    """The run cannot safely continue; reconciliation may still be required."""

    def __init__(
        self,
        reason: str,
        *,
        reconciliation: (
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
            | None
        ) = None,
    ) -> None:
        if type(reason) is not str or not reason:
            raise ControllerValueError("fatal_reason")
        if reconciliation is not None:
            reconciliation = _snapshot_reconciliation(reconciliation)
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
class ExecutionAttemptUnavailable:
    commit_certainty: ExecutionAttemptCommitCertainty

    def __post_init__(self) -> None:
        if type(self.commit_certainty) is not ExecutionAttemptCommitCertainty:
            raise ControllerValueError("execution_attempt_commit_certainty")


def _terminal_unavailability_reason(
    certainty: object,
) -> TerminalReconciliationReason | None:
    if certainty is ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED:
        return TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
    if certainty is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE:
        return TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
    return None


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
    ) -> bytes | ProviderJobNotFound | JobInputReadUnavailable: ...

    async def start_attempt(
        self,
        command: PreparedAttemptStart,
        /,
    ) -> (
        bytes
        | ProviderJobNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
    ): ...

    async def complete_attempt(
        self,
        command: PreparedAttemptComplete,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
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
    ): ...


class ProviderAnalysisProcessor(Protocol):
    @property
    def identity(self) -> AnalysisProcessorIdentity: ...

    async def process(
        self,
        request: AnalysisRequest,
        /,
    ) -> AnalysisSucceeded | AnalysisFailed | AnalysisIndeterminate: ...


async def run_one(
    selection: SelectedJob,
    *,
    authority: RunAuthority,
    delivery_policy: RunOneDeliveryPolicy,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
) -> (
    Submitted
    | ExistingInProgress
    | ExistingTerminal
    | SelectionNotAdmitted
    | StaleSelection
    | InputReadUnavailable
    | StartConflict
    | StartNotDelivered
    | StartReconciliationNeeded
    | CompleteReconciliationNeeded
    | FailReconciliationNeeded
    | AnalysisReconciliationNeeded
):
    """Run one admitted Job through bounded Server A lifecycle deliveries."""

    try:
        feed, selected_analysis_kind, created_at = _snapshot_selection(selection)
        generation, generation_fingerprint, output_expectation = (
            _snapshot_authority_fields(authority)
        )
        (
            maximum_input_read_deliveries,
            maximum_start_deliveries,
            maximum_terminal_deliveries,
        ) = _snapshot_delivery_policy(delivery_policy)
        result_schema_id, maximum_result_bytes, allowed_failures = output_expectation
        binding = bind_run_generation(
            generation,
            expected_fingerprint=generation_fingerprint,
            created_at=created_at,
        )
    except (ControllerValueError, TypeError, ValueError) as exc:
        reason = exc.reason if type(exc) is ControllerValueError else "invalid_run_authority"
        raise FatalRunError(reason) from None

    if binding is None:
        return SelectionNotAdmitted("created_at_outside_generation")
    if selected_analysis_kind != binding.analysis_kind_ref:
        return SelectionNotAdmitted("analysis_kind_mismatch")

    identity = analysis_processor.identity
    if type(identity) is not AnalysisProcessorIdentity:
        raise FatalRunError("processor_identity_type")
    try:
        processor_analysis_kind, processor_release = _snapshot_processor_identity(identity)
    except ControllerValueError as exc:
        raise FatalRunError(exc.reason) from None
    if processor_analysis_kind != binding.analysis_kind_ref:
        raise FatalRunError("processor_analysis_kind_mismatch")
    if processor_release != binding.provider_release_fingerprint:
        raise FatalRunError("processor_release_mismatch")

    attempt_key = provider_attempt_key(
        provider_ref=binding.provider_ref,
        run_generation_fingerprint=binding.generation_fingerprint,
        job_ref=feed.job_ref,
        input_fingerprint=feed.input_fingerprint,
    )
    # Reads cannot commit lifecycle state, so a later authoritative outcome
    # resolves earlier unavailability without mutation-ambiguity history.
    for delivery_index in range(maximum_input_read_deliveries):
        input_read_outcome = await provider_client.read_job_input(
            job_ref=feed.job_ref,
            analysis_kind_ref=binding.analysis_kind_ref,
        )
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

    start_command = prepare_attempt_start(
        job_ref=feed.job_ref,
        provider_ref=binding.provider_ref,
        provider_attempt_key=attempt_key,
    )
    # Retain one logical command across retries. A concrete adapter may refresh
    # per-delivery authentication, but it must not rebuild or alter these bytes.
    commit_possible = False
    for delivery_index in range(maximum_start_deliveries):
        start_outcome = await provider_client.start_attempt(start_command)
        if type(start_outcome) is not ExecutionAttemptUnavailable:
            break
        certainty = start_outcome.commit_certainty
        if certainty is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE:
            commit_possible = True
        elif certainty is not ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED:
            fatal_certainty_error = FatalRunError(
                "execution_attempt_commit_certainty",
                reconciliation=StartReconciliationNeeded(attempt_key),
            )
            del analysis_processor, provider_client, job_input, start_outcome, certainty
            raise fatal_certainty_error
        if delivery_index + 1 == maximum_start_deliveries:
            if commit_possible:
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
            expected_analysis_kind_ref=binding.analysis_kind_ref,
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

    request = AnalysisRequest(provider_attempt_key=attempt_key, job_input=job_input)
    outcome = await analysis_processor.process(request)
    # The processor has released request-local ownership. Later policy errors
    # must not retain verified private input or its outcome through this frame.
    del analysis_processor, request, job_input
    analysis_reconciliation = AnalysisReconciliationNeeded(
        provider_attempt_key=attempt_key,
        execution_attempt_ref=start_receipt.execution_attempt_ref,
    )
    if type(outcome) is AnalysisIndeterminate:
        return analysis_reconciliation
    if type(outcome) is AnalysisSucceeded:
        fatal_analysis_error: FatalRunError | None = None
        try:
            outcome_schema_id, canonical_result = _snapshot_success(outcome)
        except ControllerValueError as exc:
            fatal_analysis_error = FatalRunError(
                exc.reason,
                reconciliation=analysis_reconciliation,
            )
        if fatal_analysis_error is not None:
            del outcome
            raise fatal_analysis_error
        if outcome_schema_id != result_schema_id:
            fatal_analysis_error = FatalRunError(
                "analysis_result_schema_not_allowed",
                reconciliation=analysis_reconciliation,
            )
            del outcome, outcome_schema_id, canonical_result
            raise fatal_analysis_error
        if len(canonical_result) > maximum_result_bytes:
            fatal_analysis_error = FatalRunError(
                "analysis_result_too_large",
                reconciliation=analysis_reconciliation,
            )
            del outcome, outcome_schema_id, canonical_result
            raise fatal_analysis_error

        # Authority already proved this schema/size pair fits the exact
        # envelope. Rejection here is an internal invariant failure, not a
        # processor result that can honestly be projected as a run outcome.
        complete_command = prepare_attempt_complete(
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            result_schema_id=outcome_schema_id,
            canonical_result=canonical_result,
        )
        terminal_command_sha256 = (
            "sha256:" + sha256(complete_command.canonical_body).hexdigest()
        )
        del outcome, outcome_schema_id, canonical_result, allowed_failures

        terminal_commit_possible = False
        for delivery_index in range(maximum_terminal_deliveries):
            complete_outcome = await provider_client.complete_attempt(complete_command)
            if type(complete_outcome) is not ExecutionAttemptUnavailable:
                break
            reason = _terminal_unavailability_reason(
                complete_outcome.commit_certainty
            )
            if reason is None:
                # An invalid certainty cannot establish non-commit; preserve
                # the conservative fact after releasing the private command.
                del provider_client, complete_outcome, complete_command
                reconciliation = CompleteReconciliationNeeded(
                    reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=start_receipt.execution_attempt_ref,
                    terminal_command_sha256=terminal_command_sha256,
                )
                raise FatalRunError(
                    "execution_attempt_commit_certainty",
                    reconciliation=reconciliation,
                )
            if reason is TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE:
                terminal_commit_possible = True
            if delivery_index + 1 == maximum_terminal_deliveries:
                exhausted_reason = (
                    TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                    if terminal_commit_possible
                    else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                )
                del provider_client, complete_outcome, complete_command
                return CompleteReconciliationNeeded(
                    reason=exhausted_reason,
                    provider_attempt_key=attempt_key,
                    execution_attempt_ref=start_receipt.execution_attempt_ref,
                    terminal_command_sha256=terminal_command_sha256,
                )
        del provider_client
        if type(complete_outcome) is ExecutionAttemptNotFound:
            # Public-result validation must not retain the prepared result body.
            not_found_reason = (
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                if terminal_commit_possible
                else TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
            )
            del complete_outcome, complete_command
            return CompleteReconciliationNeeded(
                reason=not_found_reason,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
        if type(complete_outcome) is ExecutionAttemptConflict:
            del complete_outcome, complete_command
            return CompleteReconciliationNeeded(
                reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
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
        return Submitted(complete_receipt)

    if type(outcome) is not AnalysisFailed:
        fatal_analysis_error = FatalRunError(
            "analysis_outcome_type",
            reconciliation=analysis_reconciliation,
        )
        del outcome
        raise fatal_analysis_error
    fatal_analysis_error = None
    try:
        failure_code, failure_message = _snapshot_failure(outcome)
    except ControllerValueError as exc:
        fatal_analysis_error = FatalRunError(
            exc.reason,
            reconciliation=analysis_reconciliation,
        )
    if fatal_analysis_error is not None:
        del outcome
        raise fatal_analysis_error
    if (failure_code, failure_message) not in allowed_failures:
        fatal_analysis_error = FatalRunError(
            "analysis_failure_not_allowed",
            reconciliation=analysis_reconciliation,
        )
        del outcome, failure_code, failure_message
        raise fatal_analysis_error
    del allowed_failures

    fail_command = prepare_attempt_fail(
        execution_attempt_ref=start_receipt.execution_attempt_ref,
        failure_code=failure_code,
        failure_message=failure_message,
    )
    terminal_command_sha256 = (
        "sha256:" + sha256(fail_command.canonical_body).hexdigest()
    )
    terminal_commit_possible = False
    for delivery_index in range(maximum_terminal_deliveries):
        fail_outcome = await provider_client.fail_attempt(fail_command)
        if type(fail_outcome) is not ExecutionAttemptUnavailable:
            break
        reason = _terminal_unavailability_reason(fail_outcome.commit_certainty)
        if reason is None:
            del provider_client, fail_outcome, fail_command
            del outcome, failure_code, failure_message
            reconciliation = FailReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
            raise FatalRunError(
                "execution_attempt_commit_certainty",
                reconciliation=reconciliation,
            )
        if reason is TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE:
            terminal_commit_possible = True
        if delivery_index + 1 == maximum_terminal_deliveries:
            exhausted_reason = (
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                if terminal_commit_possible
                else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
            )
            del provider_client, fail_outcome, fail_command
            del outcome, failure_code, failure_message
            return FailReconciliationNeeded(
                reason=exhausted_reason,
                provider_attempt_key=attempt_key,
                execution_attempt_ref=start_receipt.execution_attempt_ref,
                terminal_command_sha256=terminal_command_sha256,
            )
    del provider_client
    if type(fail_outcome) is ExecutionAttemptNotFound:
        # Public-result validation must not retain the prepared failure body.
        not_found_reason = (
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            if terminal_commit_possible
            else TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
        )
        del fail_outcome, fail_command, outcome, failure_code, failure_message
        return FailReconciliationNeeded(
            reason=not_found_reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        )
    if type(fail_outcome) is ExecutionAttemptConflict:
        del fail_outcome, fail_command, outcome, failure_code, failure_message
        return FailReconciliationNeeded(
            reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=start_receipt.execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        )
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
    del fail_outcome, fail_command, outcome, failure_code, failure_message
    return Submitted(fail_receipt)


def _snapshot_selection(
    value: object,
) -> tuple[AdmittedFeedInputFacts, str, datetime]:
    if type(value) is not SelectedJob:
        raise ControllerValueError("selection_type")
    if type(value.input_facts) is not AdmittedFeedInputFacts:
        raise ControllerValueError("input_facts_type")
    try:
        feed = AdmittedFeedInputFacts(
            job_ref=value.input_facts.job_ref,
            input_schema_id=value.input_facts.input_schema_id,
            input_fingerprint=value.input_facts.input_fingerprint,
            input_byte_length=value.input_facts.input_byte_length,
        )
    except JobInputError:
        raise ControllerValueError("invalid_input_facts") from None
    _require_analysis_kind(value.analysis_kind_ref)
    if type(value.created_at) is not datetime or value.created_at.tzinfo is not UTC:
        raise ControllerValueError("created_at")
    return feed, value.analysis_kind_ref, value.created_at


def _snapshot_authority_fields(
    value: object,
) -> tuple[
    RunGenerationIdentity,
    str,
    tuple[str, int, frozenset[tuple[str, str]]],
]:
    if type(value) is not RunAuthority:
        raise ControllerValueError("authority_type")
    generation = value.generation
    fingerprint = value.generation_fingerprint
    expectation = value.output_expectation
    if type(generation) is not RunGenerationIdentity:
        raise ControllerValueError("run_generation_type")
    if type(fingerprint) is not str or _FINGERPRINT.fullmatch(fingerprint) is None:
        raise ControllerValueError("generation_fingerprint")
    return generation, fingerprint, _snapshot_output_expectation(expectation)


def _snapshot_delivery_policy(value: object) -> tuple[int, int, int]:
    if type(value) is not RunOneDeliveryPolicy:
        raise ControllerValueError("delivery_policy_type")
    input_read_maximum = value.maximum_input_read_deliveries
    if type(input_read_maximum) is not int or input_read_maximum < 1:
        raise ControllerValueError("maximum_input_read_deliveries")
    start_maximum = value.maximum_start_deliveries
    if type(start_maximum) is not int or start_maximum < 1:
        raise ControllerValueError("maximum_start_deliveries")
    terminal_maximum = value.maximum_terminal_deliveries
    if type(terminal_maximum) is not int or terminal_maximum < 1:
        raise ControllerValueError("maximum_terminal_deliveries")
    return input_read_maximum, start_maximum, terminal_maximum


def _snapshot_output_expectation(
    value: object,
) -> tuple[str, int, frozenset[tuple[str, str]]]:
    if type(value) is not AnalysisOutputExpectation:
        raise ControllerValueError("output_expectation_type")
    result_schema_id = value.result_schema_id
    maximum_result_bytes = value.maximum_result_bytes
    transport_maximum = _maximum_result_bytes_for_schema(result_schema_id)
    if (
        type(maximum_result_bytes) is not int
        or maximum_result_bytes <= 0
        or maximum_result_bytes > transport_maximum
    ):
        raise ControllerValueError("maximum_result_bytes")
    failures = value.allowed_failures
    if type(failures) is not frozenset:
        raise ControllerValueError("allowed_failures")
    return (
        result_schema_id,
        maximum_result_bytes,
        frozenset(_snapshot_failure(failure) for failure in failures),
    )


def _snapshot_processor_identity(value: object) -> tuple[str, str]:
    if type(value) is not AnalysisProcessorIdentity:
        raise ControllerValueError("processor_identity_type")
    analysis_kind = value.analysis_kind_ref
    release = value.provider_release_fingerprint
    _require_analysis_kind(analysis_kind)
    if type(release) is not str or _FINGERPRINT.fullmatch(release) is None:
        raise ControllerValueError("processor_release_fingerprint")
    return analysis_kind, release


def _snapshot_analysis_request(value: object) -> tuple[str, VerifiedCanonicalJobInput]:
    if type(value) is not AnalysisRequest:
        raise ControllerValueError("analysis_request_type")
    _require_attempt_key(value.provider_attempt_key)
    if type(value.job_input) is not VerifiedCanonicalJobInput:
        raise ControllerValueError("verified_job_input_type")
    try:
        job_input = VerifiedCanonicalJobInput(
            job_ref=value.job_input.job_ref,
            input_fingerprint=value.job_input.input_fingerprint,
            input_byte_length=value.job_input.input_byte_length,
            canonical_input=value.job_input.canonical_input,
        )
    except JobInputError:
        raise ControllerValueError("invalid_verified_job_input") from None
    return value.provider_attempt_key, job_input


def _snapshot_failure(value: object) -> tuple[str, str]:
    if type(value) is not AnalysisFailed:
        raise ControllerValueError("analysis_failure_type")
    failure_code = value.failure_code
    failure_message = value.failure_message
    # Every execution-attempt ref has the same encoded width. Preparing against
    # this sentinel reuses the real Server A joint body validator before any
    # attempt is opened, instead of duplicating its accounting here.
    try:
        prepare_attempt_fail(
            execution_attempt_ref=_TERMINAL_VALIDATION_EXECUTION_REF,
            failure_code=failure_code,
            failure_message=failure_message,
        )
    except AttemptOutcomeError:
        raise ControllerValueError("invalid_analysis_failure") from None
    return failure_code, failure_message


def _snapshot_success(value: object) -> tuple[str, bytes]:
    if type(value) is not AnalysisSucceeded:
        raise ControllerValueError("analysis_success_type")
    result_schema_id = value.result_schema_id
    canonical_result = value.canonical_result
    _maximum_result_bytes_for_schema(result_schema_id)
    if type(canonical_result) is not bytes or not canonical_result:
        raise ControllerValueError("invalid_analysis_result")
    return result_schema_id, canonical_result


def _maximum_result_bytes_for_schema(value: object) -> int:
    """Reuse terminal-envelope validation and capacity without model parsing."""

    if type(value) is not str:
        raise ControllerValueError("result_schema_id")
    try:
        return maximum_complete_result_bytes(result_schema_id=value)
    except AttemptOutcomeError:
        raise ControllerValueError("result_schema_id") from None


def _snapshot_start_receipt(value: object) -> AttemptStartReceipt:
    if type(value) is not AttemptStartReceipt:
        raise ControllerValueError("start_receipt_type")
    try:
        return AttemptStartReceipt(
            provider_attempt_key=value.provider_attempt_key,
            execution_attempt_ref=value.execution_attempt_ref,
            started_at=value.started_at,
            disposition=value.disposition,
        )
    except ValueError:
        raise ControllerValueError("invalid_start_receipt") from None


def _snapshot_start_response(value: object) -> ValidatedStartResponse:
    if type(value) is not ValidatedStartResponse:
        raise ControllerValueError("validated_start_response_type")
    try:
        return ValidatedStartResponse(
            execution_attempt_ref=value.execution_attempt_ref,
            job_ref=value.job_ref,
            analysis_kind_ref=value.analysis_kind_ref,
            provider_ref=value.provider_ref,
            state=value.state,
            started_at=value.started_at,
            replayed=value.replayed,
        )
    except AttemptStartError:
        raise ControllerValueError("invalid_validated_start_response") from None


def _snapshot_fail_receipt(value: object) -> AttemptFailReceipt:
    if type(value) is not AttemptFailReceipt:
        raise ControllerValueError("fail_receipt_type")
    try:
        return AttemptFailReceipt(
            execution_attempt_ref=value.execution_attempt_ref,
            committed_at=value.committed_at,
            replayed=value.replayed,
        )
    except ValueError:
        raise ControllerValueError("invalid_fail_receipt") from None


def _snapshot_complete_receipt(value: object) -> AttemptCompleteReceipt:
    if type(value) is not AttemptCompleteReceipt:
        raise ControllerValueError("complete_receipt_type")
    try:
        return AttemptCompleteReceipt(
            execution_attempt_ref=value.execution_attempt_ref,
            analysis_result_ref=value.analysis_result_ref,
            committed_at=value.committed_at,
            replayed=value.replayed,
        )
    except ValueError:
        raise ControllerValueError("invalid_complete_receipt") from None


def _snapshot_terminal_receipt(
    value: object,
) -> AttemptCompleteReceipt | AttemptFailReceipt:
    if type(value) is AttemptCompleteReceipt:
        return _snapshot_complete_receipt(value)
    if type(value) is AttemptFailReceipt:
        return _snapshot_fail_receipt(value)
    raise ControllerValueError("terminal_receipt_type")


def _snapshot_reconciliation(
    value: object,
) -> (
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
):
    if type(value) is StartReconciliationNeeded:
        return StartReconciliationNeeded(value.provider_attempt_key)
    if type(value) is AnalysisReconciliationNeeded:
        return AnalysisReconciliationNeeded(
            provider_attempt_key=value.provider_attempt_key,
            execution_attempt_ref=value.execution_attempt_ref,
        )
    if type(value) is CompleteReconciliationNeeded:
        reason = value.reason
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return CompleteReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_ref,
            terminal_command_sha256=command_sha256,
        )
    if type(value) is FailReconciliationNeeded:
        reason = value.reason
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return FailReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_ref,
            terminal_command_sha256=command_sha256,
        )
    if type(value) is InvalidStartResponseEvidence:
        return InvalidStartResponseEvidence(value.provider_attempt_key)
    if type(value) is DriftingStartResponseEvidence:
        return DriftingStartResponseEvidence(value.provider_attempt_key, value.response)
    if type(value) is InvalidCompleteResponseEvidence:
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return InvalidCompleteResponseEvidence(
            attempt_key,
            execution_ref,
            command_sha256,
        )
    if type(value) is DriftingCompleteResponseEvidence:
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return DriftingCompleteResponseEvidence(
            attempt_key,
            execution_ref,
            command_sha256,
            value.response,
        )
    if type(value) is InvalidFailResponseEvidence:
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return InvalidFailResponseEvidence(
            attempt_key,
            execution_ref,
            command_sha256,
        )
    if type(value) is DriftingFailResponseEvidence:
        reason = value.reason
        attempt_key, execution_ref, command_sha256 = (
            _snapshot_terminal_evidence_fields(value)
        )
        return DriftingFailResponseEvidence(
            reason,
            attempt_key,
            execution_ref,
            command_sha256,
        )
    raise ControllerValueError("fatal_reconciliation_type")


def _snapshot_terminal_evidence_fields(value: object) -> tuple[str, str, str]:
    attempt_key = value.provider_attempt_key
    execution_ref = value.execution_attempt_ref
    fingerprint = value.terminal_command_sha256
    _require_attempt_key(attempt_key)
    _require_execution_attempt_ref(execution_ref)
    if type(fingerprint) is not str or _FINGERPRINT.fullmatch(fingerprint) is None:
        raise ControllerValueError("terminal_command_sha256")
    return attempt_key, execution_ref, fingerprint


def _snapshot_complete_response(value: object) -> ValidatedCompleteResponse:
    if type(value) is not ValidatedCompleteResponse:
        raise ControllerValueError("validated_complete_response_type")
    try:
        return ValidatedCompleteResponse(
            execution_attempt_ref=value.execution_attempt_ref,
            analysis_result_ref=value.analysis_result_ref,
            result_schema_id=value.result_schema_id,
            result_fingerprint=value.result_fingerprint,
            result_byte_length=value.result_byte_length,
            committed_at=value.committed_at,
            replayed=value.replayed,
        )
    except AttemptOutcomeError:
        raise ControllerValueError("invalid_validated_complete_response") from None


def _require_attempt_key(value: object) -> None:
    if type(value) is not str or _ATTEMPT_KEY.fullmatch(value) is None:
        raise ControllerValueError("provider_attempt_key")


def _require_execution_attempt_ref(value: object) -> None:
    if type(value) is not str or _EXECUTION_ATTEMPT_REF.fullmatch(value) is None:
        raise ControllerValueError("execution_attempt_ref")


def _require_analysis_kind(value: object) -> None:
    if type(value) is not str:
        raise ControllerValueError("analysis_kind_ref")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        encoded = b""
    if (
        not encoded
        or len(encoded) > MAX_ANALYSIS_KIND_REF_BYTES
        or value != value.strip()
        or not value.isprintable()
    ):
        raise ControllerValueError("analysis_kind_ref")
