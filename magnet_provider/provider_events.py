"""Define every provider operator event and project its reviewed facts.

Concrete event classes are the operator-facing schema catalogue. Ordinary
classes declare source objects through real slot descriptors. Construction
immediately projects those objects into immutable scalar facts; source objects
are never retained and no generic object serialization exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum, StrEnum
import re
from types import MemberDescriptorType
from typing import ClassVar, Self, TypeAlias, get_type_hints
from urllib.parse import quote

import httpx

from magnet_provider.analysis_contract import (
    AnalysisContractError,
    AnalysisRequest,
    AnalysisUnavailable as AnalysisUnavailableOutcome,
)
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptFail,
)
from magnet_provider.attempt_progress import PreparedAttemptProgress
from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    PreparedAttemptStart,
)
from magnet_provider.job_feed import JobFeedPageBudgetReached, SelectedJob
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.protocol_values import render_api_utc_timestamp
from magnet_provider.provider_product import ConfiguredProvider
import magnet_provider.run_outcome as _run_outcome


_EVENT_FACT_NAME = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
_EVENT_CODE_WORD = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_MAX_EVENT_TEXT_BYTES = 4_096
_MAX_EVENT_TUPLE_ITEMS = 64

EventFactValue: TypeAlias = (
    str
    | int
    | bool
    | None
    | Enum
    | datetime
    | tuple[str, ...]
)


class EventDestination(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class EventFact:
    name: str
    value: EventFactValue

    def __post_init__(self) -> None:
        if type(self.name) is not str or _EVENT_FACT_NAME.fullmatch(self.name) is None:
            raise TypeError("event fact name must be lower snake case")
        object.__setattr__(self, "value", _require_event_fact_value(self.value))


@dataclass(frozen=True, slots=True)
class _MemberPath:
    source_type: type[object]
    members: tuple[MemberDescriptorType, ...]
    fact_name: str

    def project(self, source_object: object, /) -> EventFact:
        value = source_object
        for member in self.members:
            value = member.__get__(value, member.__objclass__)
        return EventFact(self.fact_name, value)


@dataclass(frozen=True, slots=True)
class _SourceDeclaration:
    source_type: type[object]
    paths: tuple[_MemberPath, ...]


class _ProviderEventMeta(type):
    def __new__(
        metaclass,
        name: str,
        bases: tuple[type[object], ...],
        namespace: dict[str, object],
    ) -> _ProviderEventMeta:
        declarations: list[tuple[str, _SourceDeclaration]] = []
        for attribute_name, value in tuple(namespace.items()):
            if type(value) is _SourceDeclaration:
                declarations.append((attribute_name, value))
                del namespace[attribute_name]
        if name != "ProviderEvent":
            namespace.setdefault("__slots__", ())
        event_type = super().__new__(metaclass, name, bases, namespace)
        event_type._event_sources = tuple(declarations)
        if namespace.get("_abstract_event", False):
            event_type.event_code = ""
            return event_type
        if event_type.__module__ != __name__:
            raise TypeError("concrete provider events must live in provider_events")
        destination = getattr(event_type, "_default_destination", None)
        if type(destination) is not EventDestination:
            raise TypeError("concrete provider event must select a severity hierarchy")
        event_type.event_code = _event_code(name)
        _validate_event_declaration(event_type)
        _CONCRETE_EVENT_TYPES.append(event_type)
        return event_type


_CONCRETE_EVENT_TYPES: list[type[ProviderEvent]] = []


class ProviderEvent(metaclass=_ProviderEventMeta):
    """One immutable operator event containing reviewed scalar facts only."""

    __slots__ = ("_facts",)
    _abstract_event = True
    _default_destination: ClassVar[EventDestination | None] = None
    _event_sources: ClassVar[tuple[tuple[str, _SourceDeclaration], ...]]
    event_code: ClassVar[str]

    def __init__(self, *source_objects: object) -> None:
        declarations = type(self)._event_sources
        if len(source_objects) != len(declarations):
            raise TypeError(
                f"{type(self).__name__} requires {len(declarations)} source objects"
            )
        facts: list[EventFact] = []
        for source_object, (parameter_name, declaration) in zip(
            source_objects,
            declarations,
            strict=True,
        ):
            if type(source_object) is not declaration.source_type:
                raise TypeError(
                    f"{parameter_name} must be an exact "
                    f"{declaration.source_type.__name__}"
                )
            facts.extend(
                member_path.project(source_object)
                for member_path in declaration.paths
            )
        object.__setattr__(self, "_facts", _require_event_facts(tuple(facts)))

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("provider events are immutable")

    @property
    def facts(self) -> tuple[EventFact, ...]:
        return self._facts

    @property
    def default_destination(self) -> EventDestination:
        destination = type(self)._default_destination
        if type(destination) is not EventDestination:
            raise AssertionError("provider event destination is not closed")
        return destination

    def render(self) -> str:
        fields = [f"provider_event={self.event_code!r}"]
        fields.extend(
            f"{fact.name}={_render_event_fact_value(fact.value)}"
            for fact in self._facts
        )
        return "; ".join(fields)

    @classmethod
    def _from_facts(cls, facts: tuple[EventFact, ...], /) -> Self:
        event = cls.__new__(cls)
        object.__setattr__(event, "_facts", _require_event_facts(facts))
        return event


class DebugEvent(ProviderEvent):
    __slots__ = ()
    _abstract_event = True
    _default_destination = EventDestination.DEBUG


class InformationalEvent(ProviderEvent):
    __slots__ = ()
    _abstract_event = True
    _default_destination = EventDestination.INFO


class WarningEvent(ProviderEvent):
    __slots__ = ()
    _abstract_event = True
    _default_destination = EventDestination.WARNING


class ErrorEvent(ProviderEvent):
    __slots__ = ()
    _abstract_event = True
    _default_destination = EventDestination.ERROR


def path(
    first: MemberDescriptorType,
    *remaining: MemberDescriptorType,
) -> _MemberPath:
    """Select a nested fact through actual slot descriptors."""

    members = (first, *remaining)
    if not members:
        raise TypeError("event member path must not be empty")
    for member in members:
        _require_member_descriptor(member)
    for owner_member, nested_member in zip(members, members[1:], strict=False):
        owner = owner_member.__objclass__
        annotations = get_type_hints(owner)
        nested_type = annotations.get(owner_member.__name__)
        if nested_type is not nested_member.__objclass__:
            raise TypeError(
                "nested event member path does not follow its declared field type"
            )
    return _MemberPath(
        source_type=first.__objclass__,
        members=members,
        fact_name=members[-1].__name__,
    )


def source(
    first: MemberDescriptorType | _MemberPath,
    *remaining: MemberDescriptorType | _MemberPath,
) -> _SourceDeclaration:
    """Declare the reviewed fields projected from one source object."""

    selected = (first, *remaining)
    paths = tuple(
        item if type(item) is _MemberPath else path(item)
        for item in selected
    )
    source_type = paths[0].source_type
    if any(member_path.source_type is not source_type for member_path in paths):
        raise TypeError("one source declaration cannot mix source object types")
    return _SourceDeclaration(source_type=source_type, paths=paths)


def provider_event_types() -> tuple[type[ProviderEvent], ...]:
    """Return the complete concrete catalogue in declaration order."""

    return tuple(_CONCRETE_EVENT_TYPES)


def _require_member_descriptor(value: object) -> MemberDescriptorType:
    if type(value) is not MemberDescriptorType:
        raise TypeError("event fields must be actual slot member descriptors")
    owner = value.__objclass__
    if not isinstance(owner, type) or value.__name__ not in get_type_hints(owner):
        raise TypeError("event member descriptor must name a declared field")
    return value


def _event_code(class_name: str) -> str:
    return _EVENT_CODE_WORD.sub("_", class_name).lower()


def _validate_event_declaration(event_type: type[ProviderEvent]) -> None:
    names = [
        member_path.fact_name
        for _parameter_name, declaration in event_type._event_sources
        for member_path in declaration.paths
    ]
    if len(names) != len(set(names)):
        raise TypeError("event declaration projects duplicate fact names")


def _require_event_facts(facts: tuple[EventFact, ...]) -> tuple[EventFact, ...]:
    if type(facts) is not tuple or any(type(fact) is not EventFact for fact in facts):
        raise TypeError("event facts must be an exact EventFact tuple")
    names = tuple(fact.name for fact in facts)
    if len(names) != len(set(names)):
        raise ValueError("event facts must have unique names")
    return facts


def _require_event_fact_value(value: object) -> EventFactValue:
    if type(value) is str:
        try:
            encoded = value.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise TypeError("event text fact must be valid UTF-8") from None
        if len(encoded) > _MAX_EVENT_TEXT_BYTES:
            raise ValueError("event text fact is too large")
        return value
    if type(value) is bool:
        return value
    if type(value) is int:
        return value
    if value is None:
        return None
    if isinstance(value, Enum):
        _require_event_fact_value(value.value)
        return value
    if type(value) is datetime:
        render_api_utc_timestamp(value)
        return value
    if type(value) is tuple:
        if len(value) > _MAX_EVENT_TUPLE_ITEMS or any(
            type(item) is not str for item in value
        ):
            raise TypeError("event tuple fact must contain bounded text only")
        for item in value:
            _require_event_fact_value(item)
        return value
    raise TypeError("event facts admit only the closed safe scalar vocabulary")


def _render_event_fact_value(value: EventFactValue) -> str:
    if isinstance(value, Enum):
        return repr(value.value)
    if type(value) is datetime:
        return repr(render_api_utc_timestamp(value))
    return repr(value)


def _facts(**values: EventFactValue) -> tuple[EventFact, ...]:
    return tuple(EventFact(name, value) for name, value in values.items())


def _identity_facts(
    identity: AnalysisImplementationIdentity,
) -> tuple[EventFact, EventFact]:
    if type(identity) is not AnalysisImplementationIdentity:
        raise TypeError("event identity must be an AnalysisImplementationIdentity")
    return (
        EventFact("implementation_ref", identity.implementation_ref),
        EventFact("analysis_kind_ref", identity.analysis_kind_ref),
    )


def _require_named_instance(
    value: object,
    *,
    module: str,
    names: frozenset[str],
) -> object:
    value_type = type(value)
    if value_type.__module__ != module or value_type.__name__ not in names:
        expected = ", ".join(sorted(names))
        raise TypeError(f"event source must be one exact {module} {expected}")
    return value


def _response_correlation_facts(
    http_status: int,
    headers: httpx.Headers,
) -> tuple[EventFact, ...]:
    if type(http_status) is not int or not 100 <= http_status <= 599:
        raise TypeError("HTTP event status must be an exact response status")
    if type(headers) is not httpx.Headers:
        raise TypeError("HTTP event headers must be exact httpx.Headers")
    facts: list[EventFact] = [EventFact("http_status", http_status)]
    request_id = _single_header(headers, "x-request-id")
    if request_id is not None and _is_header_safe_request_id(request_id):
        facts.append(
            EventFact(
                "server_a_request_instance",
                f"urn:nmr-api:request:{quote(request_id, safe='')}",
            )
        )
    edge_request_id = _single_header(headers, "nmr-edge-request-id")
    if edge_request_id is not None and _is_header_safe_request_id(edge_request_id):
        facts.append(
            EventFact(
                "edge_request_id_percent_encoded",
                quote(edge_request_id, safe=""),
            )
        )
    return tuple(facts)


def _single_header(headers: httpx.Headers, name: str) -> str | None:
    values = headers.get_list(name)
    return values[0] if len(values) == 1 else None


def _is_header_safe_request_id(value: str) -> bool:
    if not value or len(value) > 128:
        return False
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        return False
    return all(0x21 <= byte <= 0x7E for byte in encoded)


class ServerANonSuccessResponse(InformationalEvent):
    @classmethod
    def observe(cls, http_status: int, headers: httpx.Headers, /) -> Self:
        return cls._from_facts(_response_correlation_facts(http_status, headers))


class ServerAProblemDiagnostic(DebugEvent):
    @classmethod
    def observe(
        cls,
        http_status: int,
        headers: httpx.Headers,
        problem: object,
        /,
    ) -> Self:
        _require_named_instance(
            problem,
            module="magnet_provider.provider_http",
            names=frozenset({"_ValidatedProblem"}),
        )
        diagnostic = getattr(problem, "diagnostic")
        _require_named_instance(
            diagnostic,
            module="magnet_provider.provider_http",
            names=frozenset({"_ProblemDiagnostic"}),
        )
        code = getattr(diagnostic, "code")
        detail = getattr(diagnostic, "detail")
        if type(code) is not str or not isinstance(detail, str):
            raise TypeError("Server A problem diagnostic facts are invalid")
        return cls._from_facts(
            (
                *_response_correlation_facts(http_status, headers),
                EventFact("code", code),
                EventFact("detail", str(detail)),
            )
        )


class InterpreterRoute(InformationalEvent):
    @classmethod
    def observe(
        cls,
        *,
        provider_attempt_key: str,
        disposition: str,
        configuration_id: str | None,
        attempted_configuration_ids: tuple[str, ...],
    ) -> Self:
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                disposition=disposition,
                configuration_id=configuration_id,
                attempted_configuration_ids=attempted_configuration_ids,
            )
        )


class InterpreterEndpointFailure(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        configuration_id: str,
        failure_kind: str,
        failure_reason: str,
        failure_state: str | None = None,
    ) -> Self:
        facts = list(
            _facts(
                configuration_id=configuration_id,
                failure_kind=failure_kind,
                failure_reason=failure_reason,
            )
        )
        if failure_state is not None:
            facts.append(EventFact("failure_state", failure_state))
        return cls._from_facts(tuple(facts))


class IncompleteTerminalIntentDiscarded(WarningEvent):
    pass


class ProgressConfirmed(InformationalEvent):
    @classmethod
    def observe(
        cls,
        provider_attempt_key: str,
        command: PreparedAttemptProgress,
        confirmed_at: datetime,
        /,
    ) -> Self:
        if type(command) is not PreparedAttemptProgress:
            raise TypeError("progress event command is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=command.execution_attempt_ref,
                phase=command.phase,
                condition_code=command.condition_code,
                updated_at=confirmed_at,
            )
        )


class ProgressUnconfirmed(WarningEvent):
    @classmethod
    def observe(
        cls,
        provider_attempt_key: str,
        command: PreparedAttemptProgress,
        reason: str,
        /,
    ) -> Self:
        if type(command) is not PreparedAttemptProgress:
            raise TypeError("progress event command is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=command.execution_attempt_ref,
                phase=command.phase,
                condition_code=command.condition_code,
                reason=reason,
            )
        )

    @classmethod
    def observe_condition(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        condition_code: str | None,
        reason: str,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        if type(request) is not AnalysisRequest:
            raise TypeError("progress event request is invalid")
        return cls._from_facts(
            (
                *_facts(
                    provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    condition_code=condition_code,
                    reason=reason,
                ),
                *_identity_facts(identity),
            )
        )


class AttemptStarted(InformationalEvent):
    start = source(
        PreparedAttemptStart.job_ref,
        PreparedAttemptStart.provider_attempt_key,
    )
    receipt = source(
        AttemptStartReceipt.execution_attempt_ref,
        AttemptStartReceipt.started_at,
    )


class AttemptCompleted(InformationalEvent):
    @classmethod
    def observe(
        cls,
        provider_attempt_key: str,
        receipt: AttemptCompleteReceipt,
        /,
    ) -> Self:
        if type(receipt) is not AttemptCompleteReceipt:
            raise TypeError("attempt completion receipt is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=receipt.execution_attempt_ref,
                analysis_result_ref=receipt.analysis_result_ref,
                committed_at=receipt.committed_at,
                replayed=receipt.replayed,
            )
        )


class AttemptFailed(InformationalEvent):
    @classmethod
    def observe(
        cls,
        provider_attempt_key: str,
        command: PreparedAttemptFail,
        receipt: AttemptFailReceipt,
        /,
    ) -> Self:
        if type(command) is not PreparedAttemptFail:
            raise TypeError("attempt failure command is invalid")
        if type(receipt) is not AttemptFailReceipt:
            raise TypeError("attempt failure receipt is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=receipt.execution_attempt_ref,
                failure_code=command.failure_code,
                committed_at=receipt.committed_at,
                replayed=receipt.replayed,
            )
        )


class TerminalIntentStoreFailed(WarningEvent):
    @classmethod
    def observe(cls, error: object, /) -> Self:
        _require_named_instance(
            error,
            module="magnet_provider.terminal_intent",
            names=frozenset({"TerminalIntentError", "TerminalIntentUnavailable"}),
        )
        return cls._from_facts(
            _facts(operation=getattr(error, "operation"), reason=getattr(error, "reason"))
        )


class TerminalIntentStoreUnavailable(InformationalEvent):
    @classmethod
    def observe(cls, error: object, /) -> Self:
        _require_named_instance(
            error,
            module="magnet_provider.terminal_intent",
            names=frozenset({"TerminalIntentUnavailable"}),
        )
        return cls._from_facts(
            _facts(operation=getattr(error, "operation"), reason=getattr(error, "reason"))
        )


class TerminalIntentStoreRecovered(InformationalEvent):
    pass


class TerminalIntentRecovered(InformationalEvent):
    @classmethod
    def observe(cls, intent: object, /) -> Self:
        _require_named_instance(
            intent,
            module="magnet_provider.terminal_intent",
            names=frozenset({"TerminalIntent"}),
        )
        command = getattr(intent, "command")
        return cls._from_facts(
            _facts(
                provider_attempt_key=getattr(intent, "provider_attempt_key"),
                execution_attempt_ref=getattr(command, "execution_attempt_ref"),
            )
        )


class TerminalIntentRetired(TerminalIntentRecovered):
    pass


class CleanupFailed(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        operation: str,
        reason: str | None = None,
        identity: AnalysisImplementationIdentity | None = None,
        resource_name: str | None = None,
    ) -> Self:
        facts: list[EventFact] = [EventFact("operation", operation)]
        if reason is not None:
            facts.append(EventFact("reason", reason))
        if identity is not None or resource_name is not None:
            if identity is None or resource_name is None:
                raise TypeError("cleanup ownership facts must be supplied together")
            facts.extend(_identity_facts(identity))
            facts.append(EventFact("resource_name", resource_name))
        return cls._from_facts(tuple(facts))


class FatalRun(InformationalEvent):
    @classmethod
    def observe(cls, error_or_reason: object, /) -> Self:
        reason = (
            getattr(error_or_reason, "reason")
            if type(error_or_reason).__module__ == "magnet_provider.run_outcome"
            and type(error_or_reason).__name__ == "FatalRunError"
            else error_or_reason
        )
        return cls._from_facts(_facts(reason=reason))


class StatusPublishFailed(InformationalEvent):
    pass


class ShutdownForced(InformationalEvent):
    pass


class ProviderOperationsFailed(InformationalEvent):
    pass


class AnalysisProcessorUnavailable(InformationalEvent):
    identity = source(
        AnalysisImplementationIdentity.implementation_ref,
        AnalysisImplementationIdentity.analysis_kind_ref,
    )


class AttemptObservationUnavailable(InformationalEvent):
    pass


class AttemptObservationRecovered(InformationalEvent):
    pass


class AnalysisUnavailable(InformationalEvent):
    identity = source(
        AnalysisImplementationIdentity.implementation_ref,
        AnalysisImplementationIdentity.analysis_kind_ref,
    )


class AnalysisRecovered(InformationalEvent):
    @classmethod
    def observe(
        cls,
        identity: AnalysisImplementationIdentity,
        retry_count: int,
        /,
    ) -> Self:
        return cls._from_facts(
            (EventFact("retry_count", retry_count), *_identity_facts(identity))
        )


class TerminalRetentionUnavailable(InformationalEvent):
    @classmethod
    def observe(cls, error: object, /) -> Self:
        return cls._from_facts(TerminalIntentStoreUnavailable.observe(error).facts)


class TerminalRetirementUnavailable(InformationalEvent):
    @classmethod
    def observe(cls, error: object, /) -> Self:
        return cls._from_facts(TerminalIntentStoreUnavailable.observe(error).facts)


class TerminalDeliveryUnavailable(InformationalEvent):
    pass


class FeedCapacityReached(InformationalEvent):
    outcome = source(JobFeedPageBudgetReached.has_provider_execution_attempt)


class AttemptInProgress(InformationalEvent):
    outcome = source(
        path(
            _run_outcome.ExistingInProgress.start_receipt,
            AttemptStartReceipt.provider_attempt_key,
        ),
        path(
            _run_outcome.ExistingInProgress.start_receipt,
            AttemptStartReceipt.execution_attempt_ref,
        ),
        path(
            _run_outcome.ExistingInProgress.start_receipt,
            AttemptStartReceipt.started_at,
        ),
    )


class AttemptConflict(InformationalEvent):
    outcome = source(_run_outcome.StartConflict.provider_attempt_key)


class ReconciliationRequired(InformationalEvent):
    @classmethod
    def observe(
        cls,
        identity: AnalysisImplementationIdentity,
        outcome: _run_outcome.ReconciliationEvidence,
        /,
    ) -> Self:
        return cls._from_facts(
            (*_reconciliation_facts(outcome), *_identity_facts(identity))
        )


class JobCancelled(InformationalEvent):
    outcome = source(
        _run_outcome.JobCancelled.provider_attempt_key,
        _run_outcome.JobCancelled.execution_attempt_ref,
    )


class AttemptTerminalReplayed(InformationalEvent):
    selection = source(
        path(
            SelectedJob.input_facts,
            AdmittedFeedInputFacts.job_ref,
        )
    )
    receipt = source(
        AttemptStartReceipt.provider_attempt_key,
        AttemptStartReceipt.execution_attempt_ref,
        AttemptStartReceipt.disposition,
        AttemptStartReceipt.started_at,
    )


class ServerAUnavailable(InformationalEvent):
    pass


class JobFeedUnavailable(InformationalEvent):
    pass


class JobFeedInvalid(InformationalEvent):
    @classmethod
    def observe(cls, error: object, /) -> Self:
        _require_named_instance(
            error,
            module="magnet_provider.job_feed",
            names=frozenset({"JobFeedError"}),
        )
        return cls._from_facts(_facts(reason=getattr(error, "reason")))


class UnexpectedInternalException(InformationalEvent):
    pass


class AttemptObservationFailed(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        provider_attempt_key: str,
        execution_attempt_ref: str,
        error: object,
    ) -> Self:
        _require_named_instance(
            error,
            module="magnet_provider.controller",
            names=frozenset({"_AttemptObservationError"}),
        )
        return cls._from_facts(
            _facts(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                reason=getattr(error, "reason"),
            )
        )


class AnalysisRetryBoundaryViolation(ErrorEvent):
    @classmethod
    def observe(
        cls,
        *,
        provider_attempt_key: str,
        execution_attempt_ref: str,
        outcome: AnalysisUnavailableOutcome,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        if type(outcome) is not AnalysisUnavailableOutcome:
            raise TypeError("analysis unavailable event outcome is invalid")
        return cls._from_facts(
            (
                *_facts(
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    unavailability_kind=outcome.kind,
                ),
                *_identity_facts(identity),
            )
        )


class AnalysisFailurePolicyDrift(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        failure_kind: str,
        error: AnalysisContractError,
    ) -> Self:
        if type(request) is not AnalysisRequest or type(error) is not AnalysisContractError:
            raise TypeError("analysis failure policy event source is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=request.provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                failure_kind=failure_kind,
                reason=error.reason,
            )
        )


class AnalysisFailureHeld(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        failure_kind: str,
    ) -> Self:
        if type(request) is not AnalysisRequest:
            raise TypeError("analysis failure event request is invalid")
        return cls._from_facts(
            _facts(
                provider_attempt_key=request.provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                failure_kind=failure_kind,
            )
        )


def _retry_facts(
    *,
    request: AnalysisRequest,
    execution_attempt_ref: str,
    unavailability_kind: str,
    identity: AnalysisImplementationIdentity,
    retry_count: int | None = None,
    control_stage: str | None = None,
    previous_unavailability_kind: str | None = None,
) -> tuple[EventFact, ...]:
    if type(request) is not AnalysisRequest:
        raise TypeError("analysis retry event request is invalid")
    facts: list[EventFact] = list(
        _facts(
            provider_attempt_key=request.provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        )
    )
    if previous_unavailability_kind is not None:
        facts.append(
            EventFact("previous_unavailability_kind", previous_unavailability_kind)
        )
    facts.append(EventFact("unavailability_kind", unavailability_kind))
    if retry_count is not None:
        facts.append(EventFact("retry_count", retry_count))
    if control_stage is not None:
        facts.append(EventFact("control_stage", control_stage))
    facts.extend(_identity_facts(identity))
    return tuple(facts)


class AnalysisRetryStarted(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        unavailability_kind: str,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        return cls._from_facts(
            _retry_facts(
                request=request,
                execution_attempt_ref=execution_attempt_ref,
                unavailability_kind=unavailability_kind,
                identity=identity,
            )
        )


class AnalysisRetryKindChanged(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        previous_unavailability_kind: str,
        unavailability_kind: str,
        retry_count: int,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        return cls._from_facts(
            _retry_facts(
                request=request,
                execution_attempt_ref=execution_attempt_ref,
                previous_unavailability_kind=previous_unavailability_kind,
                unavailability_kind=unavailability_kind,
                retry_count=retry_count,
                identity=identity,
            )
        )


class AnalysisRetryRecovered(InformationalEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        unavailability_kind: str,
        retry_count: int,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        return cls._from_facts(
            _retry_facts(
                request=request,
                execution_attempt_ref=execution_attempt_ref,
                unavailability_kind=unavailability_kind,
                retry_count=retry_count,
                identity=identity,
            )
        )


class AnalysisRetryStoppedByControl(WarningEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        unavailability_kind: str,
        retry_count: int,
        control_stage: str,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        return cls._from_facts(
            _retry_facts(
                request=request,
                execution_attempt_ref=execution_attempt_ref,
                unavailability_kind=unavailability_kind,
                retry_count=retry_count,
                control_stage=control_stage,
                identity=identity,
            )
        )


class AnalysisRetryCancelled(InformationalEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        unavailability_kind: str,
        retry_count: int,
        control_stage: str,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        return cls._from_facts(
            _retry_facts(
                request=request,
                execution_attempt_ref=execution_attempt_ref,
                unavailability_kind=unavailability_kind,
                retry_count=retry_count,
                control_stage=control_stage,
                identity=identity,
            )
        )


class AnalysisOutcomeInvalid(ErrorEvent):
    @classmethod
    def observe(
        cls,
        *,
        request: AnalysisRequest,
        execution_attempt_ref: str,
        identity: AnalysisImplementationIdentity,
    ) -> Self:
        if type(request) is not AnalysisRequest:
            raise TypeError("invalid analysis outcome event request is invalid")
        return cls._from_facts(
            (
                *_facts(
                    provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                ),
                *_identity_facts(identity),
            )
        )


class ProviderHelloUnavailable(InformationalEvent):
    pass


class ProviderHelloPublished(InformationalEvent):
    @classmethod
    def observe(cls, accepted_at: datetime, /) -> Self:
        return cls._from_facts(_facts(accepted_at=accepted_at))


class AnalysisImplementationActivationFailed(ErrorEvent):
    @classmethod
    def observe(
        cls,
        identity: AnalysisImplementationIdentity,
        reason: str,
        /,
    ) -> Self:
        return cls._from_facts((*_identity_facts(identity), EventFact("reason", reason)))


class StartupValidated(InformationalEvent):
    configured = source(
        ConfiguredProvider.product_id,
        ConfiguredProvider.config_schema_id,
    )


class ProcessFailed(ErrorEvent):
    @classmethod
    def observe(cls, error: BaseException | None, /) -> Self:
        return cls._from_facts(_startup_failure_facts(error))


class StartupValidationFailed(ErrorEvent):
    @classmethod
    def observe(cls, error: BaseException | None, /) -> Self:
        return cls._from_facts(_startup_failure_facts(error))


def _startup_failure_facts(
    error: BaseException | None,
) -> tuple[EventFact, ...]:
    if error is None:
        return ()
    error_type = type(error)
    if error_type.__module__ == "magnet_provider.provider_process" and (
        error_type.__name__ == "_StartupValidationError"
    ):
        return _facts(stage=getattr(error, "stage"), detail=getattr(error, "detail"))
    if error_type.__module__ == "magnet_provider.analysis_lane_service" and (
        error_type.__name__ == "AnalysisImplementationPreparationStartupError"
    ):
        identity = getattr(error, "identity")
        return (
            *_facts(stage=getattr(error, "stage")),
            *_identity_facts(identity),
            *_facts(
                preparation_stage=getattr(error, "preparation_stage"),
                detail=getattr(error, "detail"),
            ),
        )
    if error_type.__module__ == "magnet_provider.analysis_lane_service" and (
        error_type.__name__ == "InvalidAnalysisRuntimeStartupError"
    ):
        identity = getattr(error, "identity")
        return (
            *_facts(stage=getattr(error, "stage")),
            *_identity_facts(identity),
            *_facts(detail=getattr(error, "detail")),
        )
    return ()


def _reconciliation_facts(
    outcome: _run_outcome.ReconciliationEvidence,
) -> tuple[EventFact, ...]:
    protocol_failure_reason: Enum | None = None
    if type(outcome) is _run_outcome.StartReconciliationNeeded:
        values: list[EventFact] = list(
            _facts(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="required",
            )
        )
        protocol_failure_reason = outcome.protocol_failure_reason
    elif type(outcome) is _run_outcome.AnalysisReconciliationNeeded:
        values = list(
            _facts(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="analysis",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                reconciliation_reason=outcome.reason,
            )
        )
    elif type(outcome) in {
        _run_outcome.CompleteReconciliationNeeded,
        _run_outcome.FailReconciliationNeeded,
    }:
        stage = (
            "complete"
            if type(outcome) is _run_outcome.CompleteReconciliationNeeded
            else "fail"
        )
        values = list(
            _facts(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage=stage,
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
            )
        )
        protocol_failure_reason = outcome.protocol_failure_reason
    elif type(outcome) in {
        _run_outcome.InvalidStartResponseEvidence,
        _run_outcome.DriftingStartResponseEvidence,
    }:
        evidence = (
            "invalid_response"
            if type(outcome) is _run_outcome.InvalidStartResponseEvidence
            else "drifting_response"
        )
        values = list(
            _facts(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence=evidence,
                reconciliation_reason=outcome.reason,
            )
        )
    elif type(outcome) in {
        _run_outcome.InvalidCompleteResponseEvidence,
        _run_outcome.DriftingCompleteResponseEvidence,
        _run_outcome.InvalidFailResponseEvidence,
        _run_outcome.DriftingFailResponseEvidence,
    }:
        stage = (
            "complete"
            if type(outcome)
            in {
                _run_outcome.InvalidCompleteResponseEvidence,
                _run_outcome.DriftingCompleteResponseEvidence,
            }
            else "fail"
        )
        evidence = (
            "invalid_response"
            if type(outcome)
            in {
                _run_outcome.InvalidCompleteResponseEvidence,
                _run_outcome.InvalidFailResponseEvidence,
            }
            else "drifting_response"
        )
        values = list(
            _facts(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage=stage,
                reconciliation_evidence=evidence,
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
            )
        )
    else:
        raise TypeError("reconciliation event evidence type is not closed")
    if protocol_failure_reason is not None:
        values.append(EventFact("protocol_failure_reason", protocol_failure_reason))
    return tuple(values)
