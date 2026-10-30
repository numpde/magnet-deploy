"""Own the provider's complete scalar operator-event contract."""

from dataclasses import MISSING, dataclass, field, fields
from datetime import datetime
from enum import Enum
from functools import cache
import re
from types import MappingProxyType, UnionType
from typing import ClassVar, get_args, get_origin

from magnet_provider.protocol_values import render_api_utc_timestamp


_MAX_EVENT_NAME_LENGTH = 96
_EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,95}\Z")
_EVENT_LABEL = re.compile(
    r"_?[a-z][a-z0-9_]{0,95}(?:\._?[a-z][a-z0-9_]{0,95})*\Z"
)
_EVENT_FIELDS = frozenset({"provider_event", "interpreter_event"})
_LABEL_METADATA = "provider_event_label"
_OMIT_NONE_METADATA = "provider_event_omit_none"
_MAX_EVENT_FACT_TEXT_BYTES = 256 * 1_024
_MAX_EVENT_FACT_TUPLE_ITEMS = 64
_MAX_EVENT_FACT_TUPLE_TEXT_BYTES = 4_096
_MIN_EVENT_FACT_INTEGER = -(2**63)
_MAX_EVENT_FACT_INTEGER = 2**63 - 1
# Interpreter rejection diagnostics may reproduce any value admitted from one
# bounded model response. Keep that evidence intact in operator events; a
# future disclosure policy may project it at a later, explicitly owned sink.
MAX_PROVIDER_EVENT_BYTES = 512 * 1_024


class ProviderEventError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider event rejected: {reason}")


def _event_field(
    *,
    label: str | None = None,
    omit_if_none: bool = False,
    default: object = MISSING,
) -> object:
    """Declare one approved scalar fact and its stable operator label."""

    metadata = MappingProxyType(
        {
            _LABEL_METADATA: label,
            _OMIT_NONE_METADATA: omit_if_none,
        }
    )
    if default is MISSING:
        return field(metadata=metadata)
    return field(default=default, metadata=metadata)


class _EventFactKind(Enum):
    STRING = "string"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    NONE = "none"
    STRING_ENUM = "string_enum"
    TIMESTAMP = "timestamp"
    STRING_TUPLE = "string_tuple"


@dataclass(frozen=True, slots=True)
class _EventFactContract:
    kind: _EventFactKind
    optional: bool = False

    def render(self, value: object, /) -> str:
        if value is None:
            if self.optional or self.kind is _EventFactKind.NONE:
                return "None"
            raise ProviderEventError("fact_value")
        match self.kind:
            case _EventFactKind.STRING:
                if type(value) is not str:
                    raise ProviderEventError("fact_value")
                return _render_bounded_text(value)
            case _EventFactKind.INTEGER:
                if type(value) is not int:
                    raise ProviderEventError("fact_value")
                if not _MIN_EVENT_FACT_INTEGER <= value <= _MAX_EVENT_FACT_INTEGER:
                    raise ProviderEventError("fact_integer_out_of_range")
                return str(value)
            case _EventFactKind.BOOLEAN:
                if type(value) is not bool:
                    raise ProviderEventError("fact_value")
                return "True" if value else "False"
            case _EventFactKind.NONE:
                raise ProviderEventError("fact_value")
            case _EventFactKind.STRING_ENUM:
                if not isinstance(value, Enum) or type(value.value) is not str:
                    raise ProviderEventError("fact_value")
                return _render_bounded_text(value.value)
            case _EventFactKind.TIMESTAMP:
                if type(value) is not datetime:
                    raise ProviderEventError("fact_value")
                try:
                    rendered = render_api_utc_timestamp(value)
                except ValueError:
                    raise ProviderEventError("fact_value") from None
                return repr(rendered)
            case _EventFactKind.STRING_TUPLE:
                if type(value) is not tuple:
                    raise ProviderEventError("fact_value")
                if len(value) > _MAX_EVENT_FACT_TUPLE_ITEMS:
                    raise ProviderEventError("fact_tuple_too_large")
                total_bytes = 0
                for item in value:
                    if type(item) is not str:
                        raise ProviderEventError("fact_value")
                    total_bytes += _encoded_text_size(item)
                if total_bytes > _MAX_EVENT_FACT_TUPLE_TEXT_BYTES:
                    raise ProviderEventError("fact_tuple_too_large")
                return repr(value)
        raise AssertionError("provider event fact kind is not closed")


def _encoded_text_size(value: str, /) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ProviderEventError("fact_value") from None


def _render_bounded_text(value: str, /) -> str:
    if _encoded_text_size(value) > _MAX_EVENT_FACT_TEXT_BYTES:
        raise ProviderEventError("fact_text_too_large")
    return repr(value)


@cache
def _compile_event_fact_contract(
    annotation: object,
    /,
) -> _EventFactContract:
    kinds = {
        str: _EventFactKind.STRING,
        int: _EventFactKind.INTEGER,
        bool: _EventFactKind.BOOLEAN,
        type(None): _EventFactKind.NONE,
        Enum: _EventFactKind.STRING_ENUM,
        datetime: _EventFactKind.TIMESTAMP,
    }
    kind = kinds.get(annotation)
    if kind is not None:
        return _EventFactContract(kind)
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin is tuple and arguments == (str, Ellipsis):
        return _EventFactContract(_EventFactKind.STRING_TUPLE)
    if origin is UnionType:
        non_none = tuple(
            argument for argument in arguments if argument is not type(None)
        )
        if len(arguments) != 2 or len(non_none) != 1:
            raise ProviderEventError("fact_annotation")
        contract = _compile_event_fact_contract(non_none[0])
        if contract.optional or contract.kind is _EventFactKind.NONE:
            raise ProviderEventError("fact_annotation")
        return _EventFactContract(contract.kind, optional=True)
    raise ProviderEventError("fact_annotation")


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
        _render_event_message(self)

    def _validate_shape(self) -> None:
        """Validate dependencies among otherwise valid scalar facts."""

    def _omitted_fact_names(self) -> frozenset[str]:
        return frozenset()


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
        contract = _compile_event_fact_contract(event_fact.type)
        declared_label = event_fact.metadata.get(_LABEL_METADATA)
        label = declared_label or event_fact.name
        if (
            type(label) is not str
            or len(label) > _MAX_EVENT_NAME_LENGTH
            or _EVENT_LABEL.fullmatch(label) is None
        ):
            raise ProviderEventError("fact_label")
        if label in labels:
            raise ProviderEventError("duplicate_fact_label")
        labels.add(label)
        omit_if_none = event_fact.metadata.get(_OMIT_NONE_METADATA, False)
        if type(omit_if_none) is not bool:
            raise ProviderEventError("omit_if_none")
        if omit_if_none and (
            event_fact.default is not None
            or not (
                contract.optional
                or contract.kind is _EventFactKind.NONE
            )
        ):
            raise ProviderEventError("omitted_fact_contract")




@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterEndpointFailed(ProviderEvent):
    """Closed reason one endpoint attempt yielded no usable interpretation."""

    EVENT_FIELD = "interpreter_event"
    EVENT_CODE = "endpoint_failed"

    configuration_id: str
    failure_kind: str
    failure_reason: str
    diagnostic: str | None = _event_field(omit_if_none=True, default=None)
    provider_attempt_key: str | None = _event_field(omit_if_none=True, default=None)
    failure_state: str | None = _event_field(omit_if_none=True, default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProgressUnconfirmed(ProviderEvent):
    EVENT_CODE = "progress_unconfirmed"

    bound_provider_attempt_key: str | None = _event_field(
        label="self.provider_attempt_key", omit_if_none=True, default=None
    )
    request_provider_attempt_key: str | None = _event_field(
        label="request.provider_attempt_key", omit_if_none=True, default=None
    )
    bound_execution_attempt_ref: str | None = _event_field(
        label="self.execution_attempt_ref", omit_if_none=True, default=None
    )
    execution_attempt_ref: str | None = _event_field(omit_if_none=True, default=None)
    phase: Enum | None = _event_field(
        label="command.phase.value", omit_if_none=True, default=None
    )
    delivery_condition_code: str | None = _event_field(
        label="command.condition_code", default=None
    )
    retry_condition_code: str | None = _event_field(
        label="condition_code", default=None
    )
    reason: str
    detail: str | None = _event_field(omit_if_none=True, default=None)
    implementation_ref: str | None = _event_field(omit_if_none=True, default=None)
    analysis_kind_ref: str | None = _event_field(omit_if_none=True, default=None)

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

    def _omitted_fact_names(self) -> frozenset[str]:
        if self.bound_provider_attempt_key is not None:
            return frozenset({"retry_condition_code"})
        return frozenset({"delivery_condition_code"})


@dataclass(frozen=True, slots=True, kw_only=True)
class CleanupFailed(ProviderEvent):
    EVENT_CODE = "cleanup_failed"

    operation: str
    reason: str | None = _event_field(omit_if_none=True, default=None)
    implementation_ref: str | None = _event_field(
        label="identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = _event_field(
        label="identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    resource_name: str | None = _event_field(omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        owned = (
            self.implementation_ref,
            self.analysis_kind_ref,
            self.resource_name,
        )
        if not (all(value is None for value in owned) or all(value is not None for value in owned)):
            raise ProviderEventError("cleanup_owner_shape")




@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisAttemptHeld(ProviderEvent):
    """An in-progress Attempt remains held after an unresolved failure."""

    EVENT_CODE = "analysis_attempt_held"

    provider_attempt_key: str
    execution_attempt_ref: str
    failure_kind: str
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RunnerGenerationRetryStarted(ProviderEvent):
    """One generation replay is waiting for a replacement runner boot."""

    EVENT_CODE = "runner_generation_retry_started"

    provider_attempt_key: str
    reason: str
    diagnostic: str | None = _event_field(omit_if_none=True, default=None)












@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisImplementationActivationFailed(ProviderEvent):
    EVENT_CODE = "analysis_implementation_activation_failed"

    implementation_ref: str = _event_field(label="identity.implementation_ref")
    analysis_kind_ref: str = _event_field(label="identity.analysis_kind_ref")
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

    stage: str | None = _event_field(label="error.stage", omit_if_none=True, default=None)
    implementation_ref: str | None = _event_field(
        label="error.identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = _event_field(
        label="error.identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    preparation_stage: str | None = _event_field(
        label="error.preparation_stage", omit_if_none=True, default=None
    )
    detail: str | None = _event_field(label="error.detail", omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        _validate_command_failure_shape(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class StartupValidationFailed(ProviderEvent):
    """Safe diagnosis for rejected startup validation or API read verification."""

    EVENT_CODE = "startup_validation_failed"

    stage: str | None = _event_field(label="error.stage", omit_if_none=True, default=None)
    implementation_ref: str | None = _event_field(
        label="error.identity.implementation_ref", omit_if_none=True, default=None
    )
    analysis_kind_ref: str | None = _event_field(
        label="error.identity.analysis_kind_ref", omit_if_none=True, default=None
    )
    preparation_stage: str | None = _event_field(
        label="error.preparation_stage", omit_if_none=True, default=None
    )
    detail: str | None = _event_field(label="error.detail", omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        _validate_command_failure_shape(self)




@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterRoute(ProviderEvent):
    EVENT_FIELD = "interpreter_event"
    EVENT_CODE = "route"

    provider_attempt_key: str
    disposition: str
    configuration_id: str | None
    attempted_configuration_ids: tuple[str, ...]




@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptStarted(ProviderEvent):
    EVENT_CODE = "attempt_started"

    job_ref: str = _event_field(label="feed.job_ref")
    provider_attempt_key: str
    execution_attempt_ref: str
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class RunnerChildRetirementConfirmed(ProviderEvent):
    """Native child cleanup acknowledged by its owner, not scientific success."""

    EVENT_CODE = "runner_child_retirement_confirmed"

    runner_role: str
    operation: str
    returncode: int
    scratch_released: bool








@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalHandoffAccepted(ProviderEvent):
    EVENT_CODE = "terminal_handoff_accepted"

    provider_attempt_key: str
    execution_attempt_ref: str
    terminal_command_sha256: str
    operation: str




@dataclass(frozen=True, slots=True, kw_only=True)
class TerminalHandoffRetry(ProviderEvent):
    """An owned report awaits another exact handoff, without an intake ACK."""

    EVENT_CODE = "terminal_handoff_retry"

    provider_attempt_key: str
    execution_attempt_ref: str
    retry_interval_seconds: str
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FatalRun(ProviderEvent):
    EVENT_CODE = "fatal_run"

    implementation_ref: str | None = _event_field(omit_if_none=True, default=None)
    reason: str | None = _event_field(omit_if_none=True, default=None)
    error_reason: str | None = _event_field(
        label="error.reason", omit_if_none=True, default=None
    )
    detail: str | None = _event_field(omit_if_none=True, default=None)

    def _validate_shape(self) -> None:
        if (self.reason is None) == (self.error_reason is None):
            raise ProviderEventError("fatal_run_shape")


@dataclass(frozen=True, slots=True, kw_only=True)
class StatusPublishFailed(ProviderEvent):
    EVENT_CODE = "status_publish_failed"
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ShutdownForced(ProviderEvent):
    EVENT_CODE = "shutdown_forced"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderOperationsFailed(ProviderEvent):
    EVENT_CODE = "provider_operations_failed"


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisProcessorUnavailable(ProviderEvent):
    EVENT_CODE = "analysis_processor_unavailable"

    implementation_ref: str = _event_field(
        label="implementation.identity.implementation_ref"
    )
    analysis_kind_ref: str = _event_field(
        label="implementation.identity.analysis_kind_ref"
    )




@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptObservationRecovered(ProviderEvent):
    EVENT_CODE = "attempt_observation_recovered"

    provider_attempt_key: str
    execution_attempt_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisUnavailable(ProviderEvent):
    """Lane health transition, distinct from controller retry events."""

    EVENT_CODE = "analysis_unavailable"

    implementation_ref: str = _event_field(label="self.identity.implementation_ref")
    analysis_kind_ref: str = _event_field(label="self.identity.analysis_kind_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisRecovered(ProviderEvent):
    EVENT_CODE = "analysis_recovered"

    retry_count: int = _event_field(label="self._analysis_retry_count")
    implementation_ref: str = _event_field(label="self.identity.implementation_ref")
    analysis_kind_ref: str = _event_field(label="self.identity.analysis_kind_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedCapacityReached(ProviderEvent):
    EVENT_CODE = "feed_capacity_reached"

    has_provider_execution_attempt: bool






@dataclass(frozen=True, slots=True, kw_only=True)
class JobCancelled(ProviderEvent):
    EVENT_CODE = "job_cancelled"

    provider_attempt_key: str = _event_field(label="outcome.provider_attempt_key")
    execution_attempt_ref: str = _event_field(label="outcome.execution_attempt_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptExpired(ProviderEvent):
    EVENT_CODE = "attempt_expired"

    provider_attempt_key: str = _event_field(label="outcome.provider_attempt_key")
    execution_attempt_ref: str = _event_field(label="outcome.execution_attempt_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptActiveReplaySkipped(ProviderEvent):
    EVENT_CODE = "attempt_active_replay_skipped"

    job_ref: str = _event_field(label="selection.input.job_ref")
    provider_attempt_key: str
    execution_attempt_ref: str = _event_field(label="receipt.execution_attempt_ref")
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptTerminalSkipped(ProviderEvent):
    EVENT_CODE = "attempt_terminal_skipped"

    job_ref: str = _event_field(label="selection.input.job_ref")
    provider_attempt_key: str
    execution_attempt_ref: str = _event_field(label="receipt.execution_attempt_ref")
    state: str = _event_field(label="receipt.state")
    replayed: bool = _event_field(label="receipt.replayed")
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderAttemptStartFailed(ProviderEvent):
    EVENT_CODE = "provider_attempt_start_failed"

    implementation_ref: str
    job_ref: str
    provider_attempt_key: str
    campaign_may_have_committed: bool
    detail: str




@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedUnavailable(ProviderEvent):
    EVENT_CODE = "job_feed_unavailable"

    implementation_ref: str | None = _event_field(omit_if_none=True, default=None)
    reason: str | None = _event_field(omit_if_none=True, default=None)
    retry_interval_seconds: str | None = _event_field(omit_if_none=True, default=None)
    minimum_delay_seconds: str | None = _event_field(omit_if_none=True, default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedRecovered(ProviderEvent):
    EVENT_CODE = "job_feed_recovered"

    implementation_ref: str


@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedInvalid(ProviderEvent):
    EVENT_CODE = "job_feed_invalid"

    reason: str = _event_field(label="error.reason")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderIntakeReadFailed(ProviderEvent):
    EVENT_CODE = "provider_intake_read_failed"

    operation: str
    implementation_ref: str
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UnexpectedInternalException(ProviderEvent):
    EVENT_CODE = "unexpected_internal_exception"

    detail: str




@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptObservationReadFailed(ProviderEvent):
    EVENT_CODE = "attempt_observation_read_failed"

    provider_attempt_key: str
    execution_attempt_ref: str
    detail: str






@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHelloFailed(ProviderEvent):
    """Safe evidence for a refused Hello operation before process sanitization."""

    EVENT_CODE = "provider_hello_failed"
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHelloUnavailable(ProviderEvent):
    EVENT_CODE = "provider_hello_unavailable"
    detail: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHelloRejected(ProviderEvent):
    EVENT_CODE = "provider_hello_rejected"

    analysis_kind_refs: tuple[str, ...]
    retry_interval_seconds: str
    description: str
    detail: str
    minimum_delay_seconds: str | None = _event_field(omit_if_none=True, default=None)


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
    RunnerChildRetirementConfirmed,
    InterpreterEndpointFailed,
    ProgressUnconfirmed,
    CleanupFailed,
    AttemptObservationReadFailed,
    AnalysisAttemptHeld,
    RunnerGenerationRetryStarted,
    AnalysisImplementationActivationFailed,
    ProcessFailed,
    StartupValidationFailed,
    InterpreterRoute,
    AttemptStarted,
    TerminalHandoffAccepted,
    TerminalHandoffRetry,
    FatalRun,
    StatusPublishFailed,
    ShutdownForced,
    ProviderOperationsFailed,
    AnalysisProcessorUnavailable,
    AttemptObservationRecovered,
    AnalysisUnavailable,
    AnalysisRecovered,
    FeedCapacityReached,
    JobCancelled,
    AttemptExpired,
    AttemptActiveReplaySkipped,
    AttemptTerminalSkipped,
    ProviderAttemptStartFailed,
    JobFeedUnavailable,
    JobFeedRecovered,
    JobFeedInvalid,
    ProviderIntakeReadFailed,
    UnexpectedInternalException,
    ProviderHelloFailed,
    ProviderHelloUnavailable,
    ProviderHelloRejected,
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
    return _render_event_message(event)


def _render_event_message(event: ProviderEvent, /) -> str:
    event_facts = fields(event)
    rendered_facts = tuple(
        (
            event_fact,
            getattr(event, event_fact.name),
            _compile_event_fact_contract(event_fact.type).render(
                getattr(event, event_fact.name)
            ),
        )
        for event_fact in event_facts
    )
    event._validate_shape()
    fact_names = frozenset(event_fact.name for event_fact in event_facts)
    omitted_names = event._omitted_fact_names()
    if (
        type(omitted_names) is not frozenset
        or not omitted_names <= fact_names
        or any(
            getattr(event, omitted_name) is not None
            for omitted_name in omitted_names
        )
    ):
        raise ProviderEventError("omitted_fact_contract")
    message = f"{event.EVENT_FIELD}={event.EVENT_CODE!r}"
    for event_fact, value, rendered_value in rendered_facts:
        if event_fact.name in omitted_names:
            continue
        if event_fact.metadata.get(_OMIT_NONE_METADATA, False) and value is None:
            continue
        label = event_fact.metadata.get(_LABEL_METADATA) or event_fact.name
        message += f"; {label}={rendered_value}"
    if len(message.encode("utf-8")) > MAX_PROVIDER_EVENT_BYTES:
        raise ProviderEventError("event_too_large")
    return message


_validate_catalogue()
