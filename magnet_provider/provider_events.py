"""Own the provider's complete scalar operator-event contract."""

from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime
from enum import Enum
import re
from types import MappingProxyType, UnionType
from typing import ClassVar, TypeAlias, get_args, get_origin

from magnet_provider.protocol_values import render_api_utc_timestamp


_MAX_EVENT_NAME_LENGTH = 96
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_EVENT_LABEL = re.compile(
    r"_?[a-z][a-z0-9_]{0,95}(?:\._?[a-z][a-z0-9_]{0,95})*\Z"
)
_EVENT_FIELDS = frozenset({"provider_event", "interpreter_event"})
_LABEL_METADATA = "provider_event_label"
_OMIT_NONE_METADATA = "provider_event_omit_none"


EventFactValue: TypeAlias = (
    str | int | bool | None | Enum | datetime | tuple[str, ...]
)


class ProviderEventError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider event rejected: {reason}")


def event_field(
    *,
    label: str | None = None,
    omit_if_none: bool = False,
    default: object = MISSING,
) -> object:
    """Declare one approved scalar fact and its stable operator label."""

    if label is not None and (
        type(label) is not str
        or len(label) > _MAX_EVENT_NAME_LENGTH
        or _EVENT_LABEL.fullmatch(label) is None
    ):
        raise ProviderEventError("fact_label")
    if type(omit_if_none) is not bool:
        raise ProviderEventError("omit_if_none")
    if omit_if_none and default is not None:
        raise ProviderEventError("omitted_fact_default")
    metadata = MappingProxyType(
        {
            _LABEL_METADATA: label,
            _OMIT_NONE_METADATA: omit_if_none,
        }
    )
    if default is MISSING:
        return field(metadata=metadata)
    return field(default=default, metadata=metadata)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEvent:
    """One registered operator occurrence containing reviewed scalar facts."""

    EVENT_FIELD: ClassVar[str] = "provider_event"
    EVENT_CODE: ClassVar[str]

    def __init_subclass__(cls, **kwargs: object) -> None:
        if kwargs:
            raise TypeError("provider event classes accept no class options")
        if cls.__module__ != __name__:
            raise TypeError("provider event classes are sealed")

    def __post_init__(self) -> None:
        if type(self) is ProviderEvent:
            raise ProviderEventError("event_type")
        for event_fact in fields(self):
            value = getattr(self, event_fact.name)
            if event_fact.metadata.get(_OMIT_NONE_METADATA, False) and value is None:
                continue
            if not _event_fact_matches_annotation(value, event_fact.type):
                # Reject against the declared schema before the renderer sees
                # the value. No fallback conversion may widen the contract.
                raise ProviderEventError("fact_value")
        self._validate_shape()

    def _validate_shape(self) -> None:
        """Validate dependencies among otherwise valid scalar facts."""


def _event_fact_matches_annotation(value: object, annotation: object) -> bool:
    if annotation is str:
        return type(value) is str
    if annotation is bool:
        return type(value) is bool
    if annotation is int:
        return type(value) is int
    if annotation is type(None):
        return value is None
    if annotation is datetime:
        if type(value) is not datetime:
            return False
        try:
            render_api_utc_timestamp(value)
        except ValueError:
            return False
        return True
    if annotation is Enum:
        return isinstance(value, Enum) and type(value.value) is str
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is tuple:
        return (
            arguments == (str, Ellipsis)
            and type(value) is tuple
            and all(type(item) is str for item in value)
        )
    if origin is UnionType:
        return any(
            _event_fact_matches_annotation(value, argument)
            for argument in arguments
        )
    return False


def _render_event_fact_value(value: EventFactValue) -> str:
    if type(value) is str:
        return repr(value)
    if type(value) is bool:
        return "True" if value else "False"
    if type(value) is int:
        return str(value)
    if value is None:
        return "None"
    if type(value) is datetime:
        return repr(render_api_utc_timestamp(value))
    if isinstance(value, Enum) and type(value.value) is str:
        return repr(value.value)
    if type(value) is tuple and all(type(item) is str for item in value):
        return repr(value)
    raise ProviderEventError("fact_value")


def _annotation_permits_none(annotation: object) -> bool:
    return type(None) in get_args(annotation)


def _is_event_fact_annotation(annotation: object) -> bool:
    if annotation in {str, int, bool, type(None), Enum, datetime}:
        return True
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is tuple:
        return arguments == (str, Ellipsis)
    if origin is UnionType:
        return bool(arguments) and all(
            _is_event_fact_annotation(argument) for argument in arguments
        )
    return False


def _validate_event_class(event_type: type[ProviderEvent]) -> None:
    event_field_name = event_type.EVENT_FIELD
    event_code = event_type.EVENT_CODE
    if type(event_field_name) is not str or event_field_name not in _EVENT_FIELDS:
        raise ProviderEventError("event_field")
    if (
        type(event_code) is not str
        or len(event_code) > _MAX_EVENT_NAME_LENGTH
        or _EVENT_NAME.fullmatch(event_code) is None
    ):
        raise ProviderEventError("event_code")
    labels: set[str] = set()
    for event_fact in fields(event_type):
        if not _is_event_fact_annotation(event_fact.type):
            raise ProviderEventError("fact_annotation")
        label = event_fact.metadata.get(_LABEL_METADATA) or event_fact.name
        if (
            type(label) is not str
            or len(label) > _MAX_EVENT_NAME_LENGTH
            or _EVENT_LABEL.fullmatch(label) is None
        ):
            raise ProviderEventError("fact_label")
        if label in labels:
            raise ProviderEventError("duplicate_fact_label")
        labels.add(label)
        if event_fact.metadata.get(_OMIT_NONE_METADATA, False) and (
            event_fact.default is not None
            or not _annotation_permits_none(event_fact.type)
        ):
            raise ProviderEventError("omitted_fact_contract")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEndpointProblemDiagnostic(ProviderEvent):
    """Optional bounded API diagnostic for a non-success response."""

    EVENT_CODE = "provider_endpoint_problem_diagnostic"

    http_status: int
    server_a_request_instance: str | None = event_field(
        omit_if_none=True, default=None
    )
    edge_request_id_percent_encoded: str | None = event_field(
        omit_if_none=True, default=None
    )
    problem_code: str = event_field(label="api_problem_diagnostic.code")
    problem_detail: str = event_field(label="api_problem_diagnostic.detail")


@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterEndpointFailed(ProviderEvent):
    """Closed reason one interpreter endpoint did not complete."""

    EVENT_FIELD = "interpreter_event"
    EVENT_CODE = "endpoint_failed"

    configuration_id: str
    failure_kind: str
    failure_reason: str
    failure_state: str | None = event_field(omit_if_none=True, default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentIncompletePendingDiscarded(ProviderEvent):
    EVENT_CODE = "terminal_intent_incomplete_pending_discarded"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProgressUnconfirmed(ProviderEvent):
    EVENT_CODE = "progress_unconfirmed"

    bound_provider_attempt_key: str | None = event_field(
        label="self.provider_attempt_key", omit_if_none=True, default=None
    )
    request_provider_attempt_key: str | None = event_field(
        label="request.provider_attempt_key", omit_if_none=True, default=None
    )
    bound_execution_attempt_ref: str | None = event_field(
        label="self.execution_attempt_ref", omit_if_none=True, default=None
    )
    execution_attempt_ref: str | None = event_field(omit_if_none=True, default=None)
    phase: Enum | None = event_field(
        label="command.phase.value", omit_if_none=True, default=None
    )
    delivery_condition_code: str | None = event_field(
        label="command.condition_code", default=None
    )
    retry_condition_code: str | None = event_field(
        label="condition_code", default=None
    )
    reason: str
    implementation_ref: str | None = event_field(omit_if_none=True, default=None)
    analysis_kind_ref: str | None = event_field(omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        delivery = (
            self.bound_provider_attempt_key is not None
            and self.request_provider_attempt_key is None
            and self.bound_execution_attempt_ref is not None
            and self.execution_attempt_ref is None
            and self.phase is not None
            and self.retry_condition_code is None
            and self.implementation_ref is None
            and self.analysis_kind_ref is None
        )
        retry = (
            self.bound_provider_attempt_key is None
            and self.request_provider_attempt_key is not None
            and self.bound_execution_attempt_ref is None
            and self.execution_attempt_ref is not None
            and self.phase is None
            and self.delivery_condition_code is None
            and self.implementation_ref is not None
            and self.analysis_kind_ref is not None
        )
        if not (delivery or retry):
            raise ProviderEventError("progress_unconfirmed_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentStoreFailed(ProviderEvent):
    """Non-retryable loss of safe terminal-intent ownership."""

    EVENT_CODE = "terminal_intent_store_failed"

    operation: str = event_field(label="error.operation")
    reason: str = event_field(label="error.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class CleanupFailed(ProviderEvent):
    EVENT_CODE = "cleanup_failed"

    operation: str
    reason: str | None = event_field(omit_if_none=True, default=None)
    implementation_ref: str | None = event_field(
        label="identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = event_field(
        label="identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    resource_name: str | None = event_field(omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        owned = (
            self.implementation_ref,
            self.analysis_kind_ref,
            self.resource_name,
        )
        if not (all(value is None for value in owned) or all(value is not None for value in owned)):
            raise ProviderEventError("cleanup_owner_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisFailurePolicyDrift(ProviderEvent):
    """Classified failure disagreed with reviewed publication policy."""

    EVENT_CODE = "analysis_failure_policy_drift"

    provider_attempt_key: str
    execution_attempt_ref: str
    failure_kind: str
    reason: str = event_field(label="error.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisFailureHeld(ProviderEvent):
    """Reviewed policy deliberately retained a classified failure locally."""

    EVENT_CODE = "analysis_failure_held"

    provider_attempt_key: str
    execution_attempt_ref: str
    failure_kind: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryStarted(ProviderEvent):
    EVENT_CODE = "analysis_retry_started"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    unavailability_kind: str
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryKindChanged(ProviderEvent):
    EVENT_CODE = "analysis_retry_kind_changed"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    previous_unavailability_kind: str
    unavailability_kind: str
    retry_count: int
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryStoppedByControl(ProviderEvent):
    """Process control stopped retry without a scientific result."""

    EVENT_CODE = "analysis_retry_stopped_by_control"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    unavailability_kind: str
    retry_count: int
    control_stage: str
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryBoundaryViolation(ProviderEvent):
    EVENT_CODE = "analysis_retry_boundary_violation"

    provider_attempt_key: str
    execution_attempt_ref: str
    kind: str = event_field(label="outcome.kind")
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisOutcomeInvalid(ProviderEvent):
    EVENT_CODE = "analysis_outcome_invalid"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisImplementationActivationFailed(ProviderEvent):
    EVENT_CODE = "analysis_implementation_activation_failed"

    implementation_ref: str = event_field(label="identity.implementation_ref")
    analysis_kind_ref: str = event_field(label="identity.analysis_kind_ref")
    reason: str


def _validate_command_failure_shape(event: ProviderEvent) -> None:
    values = (
        getattr(event, "stage"),
        getattr(event, "implementation_ref"),
        getattr(event, "analysis_kind_ref"),
        getattr(event, "preparation_stage"),
        getattr(event, "detail"),
    )
    if all(value is None for value in values):
        return
    stage, implementation_ref, analysis_kind_ref, preparation_stage, detail = values
    valid = (
        stage is not None
        and detail is not None
        and (
            (implementation_ref is None and analysis_kind_ref is None and preparation_stage is None)
            or (
                implementation_ref is not None
                and analysis_kind_ref is not None
                and preparation_stage is None
            )
            or (
                implementation_ref is not None
                and analysis_kind_ref is not None
                and preparation_stage is not None
            )
        )
    )
    if not valid:
        raise ProviderEventError("command_failure_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessFailed(ProviderEvent):
    """Safe terminal diagnosis for a failed provider run command."""

    EVENT_CODE = "process_failed"

    stage: str | None = event_field(label="error.stage", omit_if_none=True, default=None)
    implementation_ref: str | None = event_field(
        label="error.identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = event_field(
        label="error.identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    preparation_stage: str | None = event_field(
        label="error.preparation_stage", omit_if_none=True, default=None
    )
    detail: str | None = event_field(label="error.detail", omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        _validate_command_failure_shape(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class StartupValidationFailed(ProviderEvent):
    """Safe diagnosis for rejected offline startup validation."""

    EVENT_CODE = "startup_validation_failed"

    stage: str | None = event_field(label="error.stage", omit_if_none=True, default=None)
    implementation_ref: str | None = event_field(
        label="error.identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = event_field(
        label="error.identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    preparation_stage: str | None = event_field(
        label="error.preparation_stage", omit_if_none=True, default=None
    )
    detail: str | None = event_field(label="error.detail", omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        _validate_command_failure_shape(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEndpointNonSuccessResponse(ProviderEvent):
    """Basic non-success response observation, separate from diagnostics."""

    EVENT_CODE = "provider_endpoint_non_success_response"

    http_status: int
    server_a_request_instance: str | None = event_field(
        omit_if_none=True, default=None
    )
    edge_request_id_percent_encoded: str | None = event_field(
        omit_if_none=True, default=None
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterRoute(ProviderEvent):
    EVENT_FIELD = "interpreter_event"
    EVENT_CODE = "route"

    provider_attempt_key: str
    disposition: str
    configuration_id: str | None
    attempted_configuration_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ProgressConfirmed(ProviderEvent):
    EVENT_CODE = "progress_confirmed"

    provider_attempt_key: str = event_field(label="self.provider_attempt_key")
    execution_attempt_ref: str = event_field(label="self.execution_attempt_ref")
    phase: Enum = event_field(label="command.phase.value")
    condition_code: str | None = event_field(label="command.condition_code")
    updated_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptStarted(ProviderEvent):
    EVENT_CODE = "attempt_started"

    job_ref: str = event_field(label="feed.job_ref")
    provider_attempt_key: str
    execution_attempt_ref: str
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptCompleted(ProviderEvent):
    EVENT_CODE = "attempt_completed"

    provider_attempt_key: str
    execution_attempt_ref: str = event_field(label="receipt.execution_attempt_ref")
    analysis_result_ref: str = event_field(label="receipt.analysis_result_ref")
    committed_at: datetime
    replayed: bool = event_field(label="receipt.replayed")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptFailed(ProviderEvent):
    EVENT_CODE = "attempt_failed"

    provider_attempt_key: str
    execution_attempt_ref: str = event_field(label="receipt.execution_attempt_ref")
    failure_code: str = event_field(label="command.failure_code")
    committed_at: datetime
    replayed: bool = event_field(label="receipt.replayed")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentStoreUnavailable(ProviderEvent):
    """Retryable terminal-store outage, distinct from a failed store."""

    EVENT_CODE = "terminal_intent_store_unavailable"

    operation: str = event_field(label="error.operation")
    reason: str = event_field(label="error.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentStoreRecovered(ProviderEvent):
    EVENT_CODE = "terminal_intent_store_recovered"


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentRecovered(ProviderEvent):
    EVENT_CODE = "terminal_intent_recovered"

    provider_attempt_key: str = event_field(label="intent.provider_attempt_key")
    execution_attempt_ref: str = event_field(
        label="intent.command.execution_attempt_ref"
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalIntentRetired(ProviderEvent):
    EVENT_CODE = "terminal_intent_retired"

    provider_attempt_key: str = event_field(label="intent.provider_attempt_key")
    execution_attempt_ref: str = event_field(
        label="intent.command.execution_attempt_ref"
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FatalRun(ProviderEvent):
    EVENT_CODE = "fatal_run"

    reason: str | None = event_field(omit_if_none=True, default=None)
    error_reason: str | None = event_field(
        label="error.reason", omit_if_none=True, default=None
    )

    def _validate_shape(self) -> None:
        if (self.reason is None) == (self.error_reason is None):
            raise ProviderEventError("fatal_run_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusPublishFailed(ProviderEvent):
    EVENT_CODE = "status_publish_failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class ShutdownForced(ProviderEvent):
    EVENT_CODE = "shutdown_forced"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderOperationsFailed(ProviderEvent):
    EVENT_CODE = "provider_operations_failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisProcessorUnavailable(ProviderEvent):
    EVENT_CODE = "analysis_processor_unavailable"

    implementation_ref: str = event_field(
        label="implementation.identity.implementation_ref"
    )
    analysis_kind_ref: str = event_field(
        label="implementation.identity.analysis_kind_ref"
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptObservationUnavailable(ProviderEvent):
    EVENT_CODE = "attempt_observation_unavailable"


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptObservationRecovered(ProviderEvent):
    EVENT_CODE = "attempt_observation_recovered"


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisUnavailable(ProviderEvent):
    """Lane health transition, distinct from controller retry events."""

    EVENT_CODE = "analysis_unavailable"

    implementation_ref: str = event_field(label="self.identity.implementation_ref")
    analysis_kind_ref: str = event_field(label="self.identity.analysis_kind_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRecovered(ProviderEvent):
    EVENT_CODE = "analysis_recovered"

    retry_count: int = event_field(label="self._analysis_retry_count")
    implementation_ref: str = event_field(label="self.identity.implementation_ref")
    analysis_kind_ref: str = event_field(label="self.identity.analysis_kind_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalRetentionUnavailable(ProviderEvent):
    EVENT_CODE = "terminal_retention_unavailable"

    operation: str = event_field(label="store_unavailability.operation")
    reason: str = event_field(label="store_unavailability.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalRetirementUnavailable(ProviderEvent):
    EVENT_CODE = "terminal_retirement_unavailable"

    operation: str = event_field(label="store_unavailability.operation")
    reason: str = event_field(label="store_unavailability.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalDeliveryUnavailable(ProviderEvent):
    EVENT_CODE = "terminal_delivery_unavailable"


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedCapacityReached(ProviderEvent):
    EVENT_CODE = "feed_capacity_reached"

    has_provider_execution_attempt: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptInProgress(ProviderEvent):
    EVENT_CODE = "attempt_in_progress"

    provider_attempt_key: str = event_field(label="receipt.provider_attempt_key")
    execution_attempt_ref: str = event_field(label="receipt.execution_attempt_ref")
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptConflict(ProviderEvent):
    EVENT_CODE = "attempt_conflict"

    provider_attempt_key: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciliationRequired(ProviderEvent):
    EVENT_CODE = "reconciliation_required"

    provider_attempt_key: str = event_field(label="outcome.provider_attempt_key")
    reconciliation_stage: str
    reconciliation_evidence: str
    execution_attempt_ref: str | None = event_field(
        label="outcome.execution_attempt_ref", omit_if_none=True, default=None
    )
    terminal_command_sha256: str | None = event_field(
        label="outcome.terminal_command_sha256", omit_if_none=True, default=None
    )
    reconciliation_reason: str | None = event_field(omit_if_none=True, default=None)
    protocol_failure_reason: Enum | None = event_field(
        label="protocol_failure_reason.value", omit_if_none=True, default=None
    )
    implementation_ref: str = event_field(label="identity.implementation_ref")
    analysis_kind_ref: str = event_field(label="identity.analysis_kind_ref")

    def _validate_shape(self) -> None:
        stage = self.reconciliation_stage
        evidence = self.reconciliation_evidence
        has_execution = self.execution_attempt_ref is not None
        has_command = self.terminal_command_sha256 is not None
        has_reason = self.reconciliation_reason is not None
        has_protocol = self.protocol_failure_reason is not None
        valid = False
        if evidence == "required" and stage == "start":
            valid = not has_execution and not has_command and not has_reason
        elif evidence == "required" and stage == "analysis":
            valid = has_execution and not has_command and has_reason and not has_protocol
        elif evidence == "required" and stage in {"complete", "fail"}:
            valid = (
                has_execution
                and has_command
                and has_reason
                and (
                    not has_protocol
                    or self.reconciliation_reason
                    in {
                        "delivery_proven_not_committed",
                        "delivery_commit_possible",
                    }
                )
            )
        elif evidence in {"invalid_response", "drifting_response"} and stage == "start":
            valid = not has_execution and not has_command and has_reason and not has_protocol
        elif evidence in {"invalid_response", "drifting_response"} and stage in {"complete", "fail"}:
            valid = has_execution and has_command and has_reason and not has_protocol
        if not valid:
            raise ProviderEventError("reconciliation_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class JobCancelled(ProviderEvent):
    EVENT_CODE = "job_cancelled"

    provider_attempt_key: str = event_field(label="outcome.provider_attempt_key")
    execution_attempt_ref: str = event_field(label="outcome.execution_attempt_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptTerminalReplayed(ProviderEvent):
    EVENT_CODE = "attempt_terminal_replayed"

    job_ref: str = event_field(label="selection.input_facts.job_ref")
    provider_attempt_key: str = event_field(label="receipt.provider_attempt_key")
    execution_attempt_ref: str = event_field(label="receipt.execution_attempt_ref")
    disposition: Enum = event_field(label="receipt.disposition.value")
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerAUnavailable(ProviderEvent):
    EVENT_CODE = "server_a_unavailable"


@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedUnavailable(ProviderEvent):
    EVENT_CODE = "job_feed_unavailable"


@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedInvalid(ProviderEvent):
    EVENT_CODE = "job_feed_invalid"

    reason: str = event_field(label="error.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class UnexpectedInternalException(ProviderEvent):
    EVENT_CODE = "unexpected_internal_exception"


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptObservationFailed(ProviderEvent):
    EVENT_CODE = "attempt_observation_failed"

    provider_attempt_key: str
    execution_attempt_ref: str
    reason: str = event_field(label="exc.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryRecovered(ProviderEvent):
    EVENT_CODE = "analysis_retry_recovered"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    unavailability_kind: str
    retry_count: int
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRetryCancelled(ProviderEvent):
    """Task cancellation, distinct from warning-level control stops."""

    EVENT_CODE = "analysis_retry_cancelled"

    provider_attempt_key: str = event_field(label="request.provider_attempt_key")
    execution_attempt_ref: str
    unavailability_kind: str
    retry_count: int
    control_stage: str
    implementation_ref: str
    analysis_kind_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHelloUnavailable(ProviderEvent):
    EVENT_CODE = "provider_hello_unavailable"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHelloPublished(ProviderEvent):
    EVENT_CODE = "provider_hello_published"

    accepted_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class StartupValidated(ProviderEvent):
    EVENT_CODE = "startup_validated"

    product_id: str
    config_schema_id: str


PROVIDER_EVENT_TYPES: tuple[type[ProviderEvent], ...] = (
    ProviderEndpointProblemDiagnostic,
    InterpreterEndpointFailed,
    TerminalIntentIncompletePendingDiscarded,
    ProgressUnconfirmed,
    TerminalIntentStoreFailed,
    CleanupFailed,
    AttemptObservationFailed,
    AnalysisFailurePolicyDrift,
    AnalysisFailureHeld,
    AnalysisRetryStarted,
    AnalysisRetryKindChanged,
    AnalysisRetryStoppedByControl,
    AnalysisRetryBoundaryViolation,
    AnalysisOutcomeInvalid,
    AnalysisImplementationActivationFailed,
    ProcessFailed,
    StartupValidationFailed,
    ProviderEndpointNonSuccessResponse,
    InterpreterRoute,
    ProgressConfirmed,
    AttemptStarted,
    AttemptCompleted,
    AttemptFailed,
    TerminalIntentStoreUnavailable,
    TerminalIntentStoreRecovered,
    TerminalIntentRecovered,
    TerminalIntentRetired,
    FatalRun,
    StatusPublishFailed,
    ShutdownForced,
    ProviderOperationsFailed,
    AnalysisProcessorUnavailable,
    AttemptObservationUnavailable,
    AttemptObservationRecovered,
    AnalysisUnavailable,
    AnalysisRecovered,
    TerminalRetentionUnavailable,
    TerminalRetirementUnavailable,
    TerminalDeliveryUnavailable,
    FeedCapacityReached,
    AttemptInProgress,
    AttemptConflict,
    ReconciliationRequired,
    JobCancelled,
    AttemptTerminalReplayed,
    ServerAUnavailable,
    JobFeedUnavailable,
    JobFeedInvalid,
    UnexpectedInternalException,
    AnalysisRetryRecovered,
    AnalysisRetryCancelled,
    ProviderHelloUnavailable,
    ProviderHelloPublished,
    StartupValidated,
)


def _declared_event_types() -> set[type[ProviderEvent]]:
    return {
        value
        for value in globals().values()
        if type(value) is type
        and value is not ProviderEvent
        and issubclass(value, ProviderEvent)
        and value.__module__ == __name__
    }


def _validate_catalogue() -> None:
    if len(PROVIDER_EVENT_TYPES) != 54:
        raise RuntimeError("provider event catalogue must contain 54 events")
    if len(set(PROVIDER_EVENT_TYPES)) != len(PROVIDER_EVENT_TYPES):
        raise RuntimeError("provider event catalogue contains a duplicate class")
    if set(PROVIDER_EVENT_TYPES) != _declared_event_types():
        raise RuntimeError("provider event catalogue is incomplete")
    identities: set[tuple[str, str]] = set()
    for event_type in PROVIDER_EVENT_TYPES:
        if type(event_type) is not type or not issubclass(event_type, ProviderEvent):
            raise RuntimeError("provider event catalogue contains a foreign entry")
        if "EVENT_CODE" not in event_type.__dict__:
            raise RuntimeError("provider event class lacks an explicit code")
        if "__post_init__" in event_type.__dict__:
            raise RuntimeError("provider event class overrides common validation")
        _validate_event_class(event_type)
        identity = (event_type.EVENT_FIELD, event_type.EVENT_CODE)
        if identity in identities:
            raise RuntimeError("provider event identity is duplicated")
        identities.add(identity)
    interpreter_types = {
        event_type
        for event_type in PROVIDER_EVENT_TYPES
        if event_type.EVENT_FIELD == "interpreter_event"
    }
    if interpreter_types != {InterpreterRoute, InterpreterEndpointFailed}:
        raise RuntimeError("interpreter event namespace is not closed")


def require_provider_event(value: object, /) -> ProviderEvent:
    if type(value) not in PROVIDER_EVENT_TYPES:
        raise ProviderEventError("event_type")
    return value


def render_provider_event(event: ProviderEvent, /) -> str:
    event = require_provider_event(event)
    message = f"{event.EVENT_FIELD}={event.EVENT_CODE!r}"
    for event_fact in fields(event):
        value = getattr(event, event_fact.name)
        if type(event) is ProgressUnconfirmed:
            if (
                event_fact.name == "delivery_condition_code"
                and event.bound_provider_attempt_key is None
            ):
                continue
            if (
                event_fact.name == "retry_condition_code"
                and event.request_provider_attempt_key is None
            ):
                continue
        if event_fact.metadata.get(_OMIT_NONE_METADATA, False) and value is None:
            continue
        label = event_fact.metadata.get(_LABEL_METADATA) or event_fact.name
        message += f"; {label}={_render_event_fact_value(value)}"
    return message


_validate_catalogue()
