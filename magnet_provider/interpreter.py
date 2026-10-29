"""Run generic tool interpretation across an ordered set of model endpoints.

This module owns prompts, ordered endpoint choice and scientific dispatch.
The shared SDK owns each endpoint's bounded transcript and tool repair.
An injected capability supplies the analysis-specific prompt and typed
constructor; callers own outcome policy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
import math
from pathlib import Path
import re
from typing import Generic, Protocol, TypeVar

from provider_core.result_verbosity import ResultVerbosity
from provider_core.task_boundary import contain_task_exit
from provider_core.conversation import (
    ConversationFailed, TextCorrection, ToolConversation, ToolFinished, ToolRejected,
)
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.runner_session import NativeWorkerExited

import magnet_provider.provider_events as _events
from magnet_provider.failure_message import is_failure_message
from magnet_provider.text_provenance import (
    ModelGeneratedText,
    ProviderDiagnosticText,
    UserProvidedText,
)


T = TypeVar("T")
MAX_TURNS_PER_ENDPOINT = 3
MAX_INTERPRETER_ENDPOINTS = 4
MAX_INTERPRETER_CONFIGURATION_ID_BYTES = 128
MAX_INTERPRETER_MODEL_BYTES = 256
_MAX_PROMPT_BYTES = 64 * 1024
_CONFIGURATION_ID = re.compile(
    rf"[a-z0-9][a-z0-9._-]{{0,{MAX_INTERPRETER_CONFIGURATION_ID_BYTES - 1}}}",
    re.ASCII,
)
_PROMPT_DIRECTORY = Path(__file__).with_name("prompts")
_SYSTEM_PROMPT_PATH = _PROMPT_DIRECTORY / "interpreter.md"
_CORRECTION_PROMPT_PATH = _PROMPT_DIRECTORY / "protocol_correction.md"

PromptMessage = dict[str, object]
InterpreterPrompt = list[PromptMessage]


class InterpreterProtocolError(ValueError):
    """An assistant turn did not satisfy the generic tool contract."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or not reason.strip():
            raise TypeError("reason must be non-empty text")
        self.reason = reason
        super().__init__(reason)


class InterpreterTransportError(RuntimeError):
    """One endpoint failed with an operational classification."""

    def __init__(self, reason: str = "unclassified", *, diagnostic: str | None = None) -> None:
        self.reason = _require_failure_reason(reason)
        self.diagnostic = diagnostic
        super().__init__(self.reason if diagnostic is None else f"{self.reason}: {diagnostic}")


class InterpreterRetirementError(RuntimeError):
    """An endpoint remains unsafe to replace; the diagnostic excludes private text."""

    def __init__(self, diagnostic: str) -> None:
        self.diagnostic = diagnostic
        super().__init__("Cannot continue interpretation: endpoint I/O cleanup is unconfirmed; replacement remains blocked.")


class InterpreterUnavailableReason(StrEnum):
    """The factual cause known at the interpreter boundary."""

    PROMPT_UNAVAILABLE = "prompt_unavailable"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ENDPOINTS_EXHAUSTED = "endpoints_exhausted"


class InterpreterUnavailable(RuntimeError):
    """Prompts were unavailable, the aggregate deadline expired,
    or no endpoint produced a trustworthy answer."""

    def __init__(
        self,
        reason: InterpreterUnavailableReason,
        attempted_configuration_ids: tuple[str, ...] = (),
    ) -> None:
        if type(reason) is not InterpreterUnavailableReason:
            raise TypeError("reason must be an InterpreterUnavailableReason")
        self.reason = reason
        # The production interpreter derives these IDs only from validated
        # endpoints. If an injected interpreter can construct this exception,
        # validate the tuple and each ID here before logs render the evidence.
        self.attempted_configuration_ids = attempted_configuration_ids
        attempted = ",".join(attempted_configuration_ids) or "none"
        super().__init__(
            f"{reason.value}; attempted interpreter endpoints: {attempted}"
        )


class ReportedInputProblem(ValueError):
    """The assistant completed interpretation by explaining a caller problem."""

    def __init__(
        self,
        message: ModelGeneratedText,
        *,
        configuration_id: str,
        attempted_configuration_ids: tuple[str, ...],
    ) -> None:
        if not is_failure_message(message):
            raise TypeError("message must satisfy the Attempt failure contract")
        self.message = message
        self.configuration_id = configuration_id
        self.attempted_configuration_ids = attempted_configuration_ids
        super().__init__(message)


class InterpretationCandidateRejected(ValueError):
    """An analysis-specific admission boundary supplied correction evidence."""

    def __init__(self, diagnostic: ProviderDiagnosticText) -> None:
        _require_publishable_diagnostic(diagnostic)
        self.diagnostic = diagnostic
        super().__init__(diagnostic)


class InterpretationRejected(ValueError):
    """Every configured endpoint exhausted deterministic input repair."""

    def __init__(
        self,
        diagnostic: ProviderDiagnosticText,
        *,
        configuration_id: str,
        attempted_configuration_ids: tuple[str, ...],
    ) -> None:
        _require_publishable_diagnostic(diagnostic)
        self.diagnostic = diagnostic
        self.configuration_id = configuration_id
        self.attempted_configuration_ids = attempted_configuration_ids
        super().__init__(diagnostic)


class InterpreterTool(StrEnum):
    """The complete generic tool-name vocabulary exposed to every endpoint."""

    SUBMIT_INTERPRETATION = "submit_interpretation"
    REPORT_INPUT_PROBLEM = "report_input_problem"


InterpreterComplete = Callable[
    [InterpreterPrompt, tuple[dict[str, object], ...]], Awaitable[PromptMessage],
]
InterpretationAdmission = Callable[[T], Awaitable[None]]


class InterpreterConversation(Protocol):
    """Actual tool/redaction grants and I/O owner for a shared conversation."""

    @property
    def tools(self) -> tuple[dict[str, object], ...]: ...

    @property
    def secrets(self) -> tuple[str, ...]: ...

    @property
    def identity(self) -> bytes: ...

    @property
    def retirement_confirmed(self) -> bool: ...

    async def retire(self) -> None: ...


@dataclass(frozen=True, slots=True)
class InterpreterEndpoint:
    """One configured model destination in fallback order."""

    configuration_id: str
    model: str
    complete: InterpreterComplete
    conversation: InterpreterConversation = field(repr=False)

    def __post_init__(self) -> None:
        require_interpreter_endpoint_identity(
            configuration_id=self.configuration_id,
            model=self.model,
        )
        if not callable(self.complete):
            raise TypeError("complete must be callable")


def require_interpreter_endpoint_identity(
    *,
    configuration_id: object,
    model: object,
) -> None:
    """Validate the provenance shared by prepared and live endpoints."""

    if type(configuration_id) is not str or _CONFIGURATION_ID.fullmatch(
        configuration_id
    ) is None:
        raise TypeError("configuration_id must be a bounded safe identifier")
    if type(model) is not str:
        raise TypeError("model must be bounded non-blank UTF-8 text")
    try:
        model_bytes = model.encode("utf-8")
    except UnicodeEncodeError:
        raise TypeError("model must be bounded non-blank UTF-8 text") from None
    if not model.strip() or len(model_bytes) > MAX_INTERPRETER_MODEL_BYTES:
        raise TypeError("model must be bounded non-blank UTF-8 text")


@dataclass(frozen=True, slots=True)
class InterpretationResult(Generic[T]):
    """A typed interpretation plus safe endpoint-selection provenance."""

    value: T
    verbosity: ResultVerbosity
    configuration_id: str
    model: str
    attempted_configuration_ids: tuple[str, ...]


class InterpretationCapability(Protocol[T]):
    """Supply one analysis-specific prompt and construct its typed value.

    A constructor's ``InterpreterProtocolError`` is protocol evidence that may
    trigger a repair turn; it is not automatically a caller-input failure.
    """

    @property
    def interpreter_prompt_path(self) -> Path: ...

    def construct_interpretation(self, value: object, /) -> T: ...


class _ReportedInputProblem(ValueError):
    def __init__(self, message: ModelGeneratedText) -> None:
        self.message = message
        super().__init__(message)


class _ConversationEndpoint:
    """Keep maintained call observers while delegating I/O ownership unchanged."""

    def __init__(self, endpoint: InterpreterEndpoint) -> None:
        self.endpoint = endpoint

    @property
    def identity(self):
        return self.endpoint.conversation.identity

    @property
    def retirement_confirmed(self):
        return self.endpoint.conversation.retirement_confirmed

    async def complete(self, messages, tools):
        return await self.endpoint.complete(deepcopy(messages), tools)

    async def retire(self):
        await self.endpoint.conversation.retire()


async def _run_endpoint_conversation(endpoint, prompt, correction, dispatch):
    context = endpoint.conversation
    conversation = ToolConversation(
        (_ConversationEndpoint(endpoint),), max_turns=MAX_TURNS_PER_ENDPOINT,
        secrets=context.secrets, text_correction=TextCorrection(user_content=correction),
    )
    operation = None
    try:
        return await conversation.run(prompt, context.tools, dispatch)
    except NativeWorkerExited as error:
        operation = error
        # Preserve the positive native fact before independent endpoint cleanup.
        # The scientific session retains and joins both exact cleanup owners.
        error.endpoint_cleanup = asyncio.create_task(contain_task_exit(conversation.retire))
        raise
    except BaseException as error:
        operation = error
        raise
    finally:
        if not isinstance(operation, NativeWorkerExited):
            try:
                await conversation.retire()
            except BaseException as cleanup:
                if context.retirement_confirmed:
                    if isinstance(operation, asyncio.CancelledError):
                        raise operation from cleanup
                    if isinstance(cleanup, asyncio.CancelledError):
                        raise
                raise InterpreterRetirementError(core_failure_diagnostic(cleanup, maximum_chars=4096, secrets=context.secrets)) from cleanup


async def interpret(
    *,
    source_text: UserProvidedText,
    capability: InterpretationCapability[T],
    endpoints: tuple[InterpreterEndpoint, ...],
    interpretation_timeout_seconds: float,
    report_endpoint_failure: Callable[[_events.InterpreterEndpointFailed], None],
    admit_interpretation: InterpretationAdmission[T] | None = None,
    provider_attempt_key: str | None = None,
) -> InterpretationResult[T]:
    """Return one typed interpretation using bounded repair and fallback.

    Prompt files are reread for every operation. Endpoints are tried in order
    under one aggregate deadline, each with bounded protocol-repair turns.
    Assistant-reported input problems remain distinct from local or endpoint
    unavailability. Injecting the endpoint-failure destination keeps policy
    selection outside generic interpretation and lets the caller reuse one
    logging-policy snapshot across related events.
    """

    if type(source_text) is not str or not source_text:
        raise TypeError("source_text must be non-empty text")
    _require_endpoints(endpoints)
    if admit_interpretation is not None and not callable(admit_interpretation):
        raise TypeError("admit_interpretation must be callable")
    timeout = _require_timeout(interpretation_timeout_seconds)
    try:
        base_prompt = [
            {"role": "system", "content": _read_prompt(_SYSTEM_PROMPT_PATH)},
            {
                "role": "user",
                "content": _read_prompt(capability.interpreter_prompt_path),
            },
            {"role": "user", "content": source_text},
        ]
        correction = _read_prompt(_CORRECTION_PROMPT_PATH)
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        # Prompt files are runtime dependencies. A broken hot reload is an
        # unavailable interpreter, not evidence that caller input was bad.
        raise InterpreterUnavailable(
            InterpreterUnavailableReason.PROMPT_UNAVAILABLE
        ) from error

    attempted: list[str] = []
    endpoint_failures: list[BaseException] = []
    all_endpoints_exhausted_admission_repair = True
    last_rejection: ProviderDiagnosticText | None = None
    deadline = asyncio.timeout(timeout)
    try:
        # This is the caller-visible operation bound. Endpoint adapters retain
        # their tighter per-turn bounds, while repair and fallback must share
        # one finite budget rather than multiplying it.
        async with deadline:
            for endpoint in endpoints:
                attempted.append(endpoint.configuration_id)

                async def dispatch(name, arguments):
                    try:
                        value, verbosity = _dispatch(name, arguments, capability=capability)
                        if admit_interpretation is not None:
                            await admit_interpretation(value)
                    except _ReportedInputProblem as problem:
                        raise ReportedInputProblem(
                            problem.message, configuration_id=endpoint.configuration_id,
                            attempted_configuration_ids=tuple(attempted),
                        ) from problem
                    except InterpretationCandidateRejected as rejection:
                        raise ToolRejected(rejection.diagnostic) from rejection
                    except InterpreterProtocolError as error:
                        raise ToolRejected(error.reason) from error
                    return ToolFinished((value, verbosity))

                try:
                    result = await _run_endpoint_conversation(endpoint, base_prompt, correction, dispatch)
                except InterpreterRetirementError as error:
                    _report_endpoint_failure(
                        report_endpoint_failure, endpoint.configuration_id,
                        failure_kind="transport", provider_attempt_key=provider_attempt_key,
                        failure_reason="retirement_unconfirmed", diagnostic=error.diagnostic,
                    )
                    raise
                except InterpreterTransportError as error:
                    all_endpoints_exhausted_admission_repair = False
                    endpoint_failures.append(error)
                    _report_endpoint_failure(
                        report_endpoint_failure, endpoint.configuration_id,
                        failure_kind="transport", provider_attempt_key=provider_attempt_key,
                        failure_reason=error.reason, diagnostic=error.diagnostic,
                    )
                    continue
                except InterpreterProtocolError as error:
                    all_endpoints_exhausted_admission_repair = False
                    endpoint_failures.append(error)
                    _report_endpoint_failure(
                        report_endpoint_failure, endpoint.configuration_id,
                        failure_kind="protocol", provider_attempt_key=provider_attempt_key,
                        failure_reason=error.reason,
                    )
                    continue
                except ConversationFailed as error:
                    endpoint_failures.append(error)
                    corrections = error.correction_failures
                    last = corrections[-1][1] if corrections else None
                    rejection = None if last is None else last.__cause__
                    exhausted = not error.endpoint_failures and len(corrections) == MAX_TURNS_PER_ENDPOINT
                    # Earlier repaired protocol turns do not invalidate a final
                    # scientific rejection at the endpoint's exhausted budget.
                    if exhausted and type(rejection) is InterpretationCandidateRejected:
                        last_rejection = rejection.diagnostic
                        _report_endpoint_failure(
                            report_endpoint_failure, endpoint.configuration_id,
                            failure_kind="admission", provider_attempt_key=provider_attempt_key,
                            failure_reason=rejection.diagnostic, failure_state="repair_exhausted",
                        )
                    else:
                        all_endpoints_exhausted_admission_repair = False
                        if error.endpoint_failures:
                            reason = "invalid_tool_carrier"
                        elif type(rejection) is InterpreterProtocolError:
                            reason = rejection.reason
                        else:
                            reason = str(last) if type(last) is ToolRejected else "invalid_tool_carrier"
                        _report_endpoint_failure(
                            report_endpoint_failure, endpoint.configuration_id,
                            failure_kind="protocol", provider_attempt_key=provider_attempt_key,
                            failure_reason=reason,
                            failure_state="repair_exhausted" if exhausted else "repair_unavailable",
                            diagnostic=core_failure_diagnostic(error, maximum_chars=4096, secrets=endpoint.conversation.secrets),
                        )
                    continue
                value, verbosity = result.value
                return InterpretationResult(
                    value=value, verbosity=verbosity,
                    configuration_id=endpoint.configuration_id, model=endpoint.model,
                    attempted_configuration_ids=tuple(attempted),
                )
    except TimeoutError as error:
        if not deadline.expired():
            # Endpoint adapters must translate their own operational timeouts
            # to InterpreterTransportError. Do not conceal a broken adapter
            # contract behind the aggregate-deadline failure channel.
            raise
        cancellation = error.__cause__
        if isinstance(cancellation, asyncio.CancelledError) and cancellation.__cause__ is not None:
            # The interrupted owner joined an independent failure; a routine
            # deadline retry must not discard that original failure graph.
            raise
        # Deadline expiry is operational unavailability. It must never be
        # relabelled as a caller input problem, and the attempted route remains
        # available for deliberate operator reporting.
        if attempted:
            _report_endpoint_failure(
                report_endpoint_failure,
                attempted[-1],
                failure_kind="timeout",
                provider_attempt_key=provider_attempt_key,
                failure_reason="aggregate_timeout",
            )
        raise InterpreterUnavailable(
            InterpreterUnavailableReason.DEADLINE_EXCEEDED,
            attempted_configuration_ids=tuple(attempted),
        ) from error

    if (
        last_rejection is not None
        and all_endpoints_exhausted_admission_repair
    ):
        rejected = InterpretationRejected(
            last_rejection,
            configuration_id=attempted[-1],
            attempted_configuration_ids=tuple(attempted),
        )
        if endpoint_failures:
            raise rejected from ExceptionGroup(
                "Interpreter candidate rejections",
                endpoint_failures,
            )
        raise rejected
    unavailable = InterpreterUnavailable(
        InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
        attempted_configuration_ids=tuple(attempted),
    )
    if endpoint_failures:
        raise unavailable from ExceptionGroup(
            "Interpreter endpoint failures",
            endpoint_failures,
        )
    raise unavailable


def _report_endpoint_failure(
    report: Callable[[_events.InterpreterEndpointFailed], None],
    configuration_id: str,
    *,
    failure_kind: str,
    failure_reason: str,
    failure_state: str | None = None,
    diagnostic: str | None = None,
    provider_attempt_key: str | None = None,
) -> None:
    """Project validated endpoint identity and closed facts for its destination."""

    report(
        _events.InterpreterEndpointFailed(
            configuration_id=configuration_id,
            failure_kind=failure_kind,
            failure_reason=failure_reason,
            failure_state=failure_state,
            diagnostic=diagnostic,
            provider_attempt_key=provider_attempt_key,
        )
    )


def _require_publishable_diagnostic(value: object, /) -> str:
    """Apply the existing Attempt-message contract to provider evidence."""

    if not is_failure_message(value):
        raise TypeError("diagnostic must satisfy the Attempt failure contract") from None
    return value


def _require_failure_reason(reason: object, /) -> str:
    if (
        type(reason) is not str
        or not reason
        or len(reason) > 64
        or any(
            character not in "abcdefghijklmnopqrstuvwxyz0123456789_"
            for character in reason
        )
    ):
        raise TypeError("reason must be a bounded safe identifier")
    return reason


def _require_timeout(value: object) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(
            "interpretation_timeout_seconds must be positive and finite"
        )
    return float(value)


def _require_endpoints(endpoints: tuple[InterpreterEndpoint, ...]) -> None:
    if type(endpoints) is not tuple or not endpoints:
        raise TypeError("endpoints must be a non-empty tuple")
    if len(endpoints) > MAX_INTERPRETER_ENDPOINTS:
        raise ValueError(
            f"at most {MAX_INTERPRETER_ENDPOINTS} interpreter endpoints are supported"
        )
    configuration_ids: set[str] = set()
    for endpoint in endpoints:
        if type(endpoint) is not InterpreterEndpoint:
            raise TypeError("endpoints must contain InterpreterEndpoint values")
        if endpoint.configuration_id in configuration_ids:
            raise ValueError("interpreter configuration IDs must be unique")
        configuration_ids.add(endpoint.configuration_id)


def _read_prompt(path: Path) -> str:
    with path.open("rb") as prompt_file:
        raw = prompt_file.read(_MAX_PROMPT_BYTES + 1)
    if not raw or len(raw) > _MAX_PROMPT_BYTES:
        raise ValueError("prompt must be non-empty and bounded")
    prompt = raw.decode("utf-8", errors="strict")
    if not prompt.strip():
        raise ValueError("prompt must contain non-whitespace text")
    return prompt


def _dispatch(
    name: str,
    arguments: dict[str, object],
    *,
    capability: InterpretationCapability[T],
) -> tuple[T, ResultVerbosity]:
    match name:
        case InterpreterTool.SUBMIT_INTERPRETATION:
            if set(arguments) != {"value", "verbosity"}:
                raise InterpreterProtocolError(
                    "Cannot submit interpretation: provide value and verbosity as "
                    "sibling top-level arguments. value contains only the scientific input."
                )
            try:
                verbosity = ResultVerbosity(arguments["verbosity"])
            except (ValueError, TypeError):
                raise InterpreterProtocolError(
                    "Cannot submit interpretation: verbosity must be low, medium, or max. "
                    "Use medium when the source does not request output detail."
                ) from None
            return capability.construct_interpretation(arguments["value"]), verbosity
        case InterpreterTool.REPORT_INPUT_PROBLEM if set(arguments) == {"message"}:
            message = arguments["message"]
            if type(message) is not str:
                raise InterpreterProtocolError("unexpected_tool_invocation")
            _validate_reported_problem(message)
            raise _ReportedInputProblem(ModelGeneratedText(message))
        case _:
            raise InterpreterProtocolError("unexpected_tool_invocation")


def _validate_reported_problem(message: str) -> None:
    """Apply the public failure contract before accepting a model report."""

    if not is_failure_message(message):
        raise InterpreterProtocolError("invalid_reported_input_problem")
