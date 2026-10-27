"""Define the stable contract between analysis implementations and lifecycle control."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Awaitable, Callable
import re
from typing import cast, Protocol, TypeAlias

from magnet_provider.attempt_identity import is_bounded_provider_attempt_key
from magnet_provider.attempt_outcome import (
    AttemptOutcomeError,
    require_failure_code,
    require_failure_message,
    require_maximum_result_bytes,
    require_result_schema_id,
)
from magnet_provider.attempt_progress import (
    AttemptProgressReporter,
    is_attempt_progress_condition_code,
)
from provider_core.job_input import VerifiedJobInput
from provider_core.analysis import AnalysisSession
from magnet_provider.run_generation import RunGenerationIdentity
from magnet_provider.text_provenance import (
    ModelGeneratedText,
    ProviderDiagnosticText,
)


_SAFE_CODED_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
FailureDiagnosticText: TypeAlias = ModelGeneratedText | ProviderDiagnosticText


class AnalysisContractError(ValueError):
    """An analysis-facing value violates the stable implementation contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"analysis contract rejected: {reason}")


class AnalysisOutcomeUnresolved(RuntimeError):
    """Science returned no publishable outcome; retain the live Attempt owner."""


@dataclass(frozen=True, slots=True)
class ClassifiedAnalysisFailure:
    """A determinate processor failure before API publication policy.

    Diagnostic prose retains its producer provenance so publication remains
    an explicit policy decision rather than an accidental conversion to
    reviewed product copy.
    """

    kind: str
    reported_message: FailureDiagnosticText | None = None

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
            raise AnalysisContractError(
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
        """Return an authorized API pair, or ``None`` for continual recovery."""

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
                        raise AnalysisContractError(
                            "analysis_failure_message_missing"
                        )
                    return AnalysisFailed(
                        failure_code,
                        failure.reported_message,
                    )
        raise AnalysisContractError("analysis_failure_kind_unknown")


AnalysisOutcome: TypeAlias = (
    AnalysisSucceeded
    | ClassifiedAnalysisFailure
    | AnalysisIndeterminate
    | AnalysisUnavailable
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


class ProviderAnalysisProcessor(Protocol):
    """Keep lane readiness separate from each Attempt's scientific session."""

    @property
    def analysis_kind_ref(self) -> str: ...

    async def ensure_ready(self) -> bool:
        """Establish bounded readiness; return false only for unavailability."""

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        """Construct a resource-free owner before START or interpretation."""


def require_provider_analysis_processor(
    value: object,
    /,
) -> ProviderAnalysisProcessor:
    """Return one processor only when both execution ports are callable."""

    if not callable(getattr(value, "ensure_ready", None)):
        raise TypeError("processor.ensure_ready must be callable")
    if not callable(getattr(value, "create_session", None)):
        raise TypeError("Cannot activate analysis: processor.create_session must be callable.")
    return cast(ProviderAnalysisProcessor, value)


def _validate_authority(value: RunAuthority) -> None:
    if type(value.generation) is not RunGenerationIdentity:
        raise AnalysisContractError("run_generation_type")
    try:
        require_result_schema_id(value.result_schema_id)
    except AttemptOutcomeError:
        raise AnalysisContractError("result_schema_id") from None
    try:
        require_maximum_result_bytes(value.maximum_result_bytes)
    except AttemptOutcomeError:
        raise AnalysisContractError("maximum_result_bytes") from None
    if type(value.failure_policy) is not AnalysisFailurePolicy:
        raise AnalysisContractError("analysis_failure_policy_type")


def _validate_analysis_request(value: AnalysisRequest) -> None:
    if not is_bounded_provider_attempt_key(value.provider_attempt_key):
        raise AnalysisContractError("provider_attempt_key")
    if type(value.job_input) is not VerifiedJobInput:
        raise AnalysisContractError("verified_job_input_type")


def _validate_failure(value: AnalysisFailed) -> None:
    try:
        require_failure_code(value.failure_code)
        require_failure_message(value.failure_message)
    except AttemptOutcomeError:
        raise AnalysisContractError("invalid_analysis_failure") from None


def _validate_classified_failure(value: ClassifiedAnalysisFailure) -> None:
    if (
        type(value.kind) is not str
        or _SAFE_CODED_REASON.fullmatch(value.kind) is None
    ):
        raise AnalysisContractError("invalid_classified_analysis_failure")
    try:
        if value.reported_message is not None:
            require_failure_message(value.reported_message)
    except AttemptOutcomeError:
        raise AnalysisContractError(
            "invalid_classified_analysis_failure"
        ) from None


def _validate_failure_rule(value: AnalysisFailureRule) -> None:
    if (
        type(value.kind) is not str
        or _SAFE_CODED_REASON.fullmatch(value.kind) is None
    ):
        raise AnalysisContractError("invalid_analysis_failure_rule")
    if value.publication is not None and type(value.publication) not in {
        AnalysisFailed,
        ReportedFailurePublication,
    }:
        raise AnalysisContractError("invalid_analysis_failure_publication")


def _validate_failure_policy(value: AnalysisFailurePolicy) -> None:
    if type(value.rules) is not tuple:
        raise AnalysisContractError("analysis_failure_policy_type")
    if not value.rules or any(
        type(rule) is not AnalysisFailureRule for rule in value.rules
    ):
        raise AnalysisContractError("analysis_failure_policy_rules")
    kinds = [rule.kind for rule in value.rules]
    if len(kinds) != len(set(kinds)):
        raise AnalysisContractError("analysis_failure_policy_duplicate_kind")


def _validate_success(value: AnalysisSucceeded) -> None:
    try:
        require_result_schema_id(value.result_schema_id)
    except AttemptOutcomeError:
        raise AnalysisContractError("result_schema_id") from None
    if type(value.canonical_result) is not bytes or not value.canonical_result:
        raise AnalysisContractError("invalid_analysis_result")


def _validate_analysis_unavailability(value: AnalysisUnavailable) -> None:
    if not is_attempt_progress_condition_code(value.kind):
        raise AnalysisContractError("invalid_analysis_unavailability")
