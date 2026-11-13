"""Run generic tool interpretation across an ordered set of model endpoints.

This module owns prompts, ordered endpoint choice and scientific dispatch.
The shared SDK owns each endpoint's bounded transcript and tool repair.
An injected capability supplies the analysis-specific prompt and typed
constructor; callers own outcome policy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
import math
from pathlib import Path
import re
from typing import Generic, Protocol, TypeVar

from provider_core.result_verbosity import ResultVerbosity
from provider_core.task_boundary import contain_task_exit
from provider_core.conversation import (
    ToolFinished, ToolRejected,
)
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.runner_session import NativeWorkerExited, RunnerRetirementFailed

import magnet_provider.provider_events as _events
from magnet_provider.failure_message import is_failure_message
from magnet_provider.text_provenance import (
    ModelGeneratedText,
    ProviderDiagnosticText,
    UserProvidedText,
)


T = TypeVar("T")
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

class InterpreterProtocolError(ValueError):
    """An assistant turn did not satisfy the generic tool contract."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or not reason.strip():
            raise TypeError("reason must be non-empty text")
        self.reason = reason
        super().__init__(reason)


class InterpreterEnvelopeError(InterpreterProtocolError):
    """Report only the presence of the two known tool-envelope fields."""

    def __init__(self, arguments: dict[str, object]) -> None:
        self.value_present = "value" in arguments
        self.verbosity_present = "verbosity" in arguments
        self.extra_fields_present = bool(set(arguments) - {"value", "verbosity"})
        value = "present" if self.value_present else "missing"
        verbosity = "present" if self.verbosity_present else "missing"
        extra = "present" if self.extra_fields_present else "absent"
        super().__init__(
            "Cannot submit interpretation: provide value and verbosity as sibling top-level arguments. "
            "value contains only the scientific input. Set verbosity to low, medium, or max; "
            "use medium unless the source explicitly requests another level. "
            f"Received value {value}; verbosity {verbosity}; extra fields {extra}."
        )


class InterpreterRetirementError(RuntimeError):
    """An endpoint remains unsafe to replace; the diagnostic excludes private text."""

    def __init__(self, diagnostic: str, *, owner=None, run_task=None, endpoints=None) -> None:
        self.diagnostic = diagnostic
        self.owner = owner
        self.run_task = run_task
        self.endpoints = endpoints
        super().__init__("Cannot continue interpretation: endpoint I/O cleanup is unconfirmed; replacement remains blocked.")

    async def settle(self) -> None:
        """Observe the original task and release only its confirmed interpreter owner."""
        if self.owner is None:
            raise self
        await asyncio.wait({self.run_task})
        await self.owner.retire()
        self.endpoints.release_interpretation(self.owner, self.run_task)


def _owned_model_timeout(owner, task, failure):
    """Only the original supervised HTTP timeout can await late retirement.

    This is a protected, non-public classification. An accepted tool, caller
    cancellation, unrelated exception or independent cleanup failure cannot
    become a replacement interpretation or a terminal result.
    """
    from provider_core.chat_errors import ChatFailed
    from provider_core.conversation import ConversationRetirementFailed
    from provider_core.interpreter import Interpreter
    from provider_core.transport_errors import ExchangeFailed

    if (type(owner) is not Interpreter or type(failure) is not ConversationRetirementFailed
            or owner.last_failure is not failure or not task.done() or task.cancelled()
            or task.exception() is not failure or owner.accepted_result is not None
            or not owner.failures):
        return None
    visit, request = owner.failures[-1]
    if type(request) is not ChatFailed or request.reason != "exchange_failed":
        return None
    exchange = request.cause
    if (type(exchange) is not ExchangeFailed or type(exchange.primary) is not TimeoutError
            or exchange.caller_interruption is not None
            or (exchange.interruption is not None and not isinstance(exchange.interruption, TimeoutError))):
        return None
    return visit, exchange


class InterpretingSession:
    """Retain a delayed interpreter close on its original preparation task."""

    observe_interpreter_retirement = None

    async def _wait_for_interpreter_retirement(self, retirement):
        observe = self.observe_interpreter_retirement
        if observe is None:
            return False
        if (self._phase_task is not asyncio.current_task() or self._retired
                or self._interpretation is not None or self._prepared is not None
                or self._interpreter_work != (retirement.owner, retirement.run_task)):
            raise RuntimeError("Cannot observe interpreter cleanup: this session does not own the original preparation.")
        return await observe(self._acknowledged, retirement)


class InterpreterUnavailableReason(StrEnum):
    """The factual cause known at the interpreter boundary."""

    PROMPT_UNAVAILABLE = "prompt_unavailable"
    INPUT_CONTEXT_REJECTED = "input_context_rejected"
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


class InterpretationCandidateRejected(ValueError):
    """An analysis-specific admission boundary supplied correction evidence."""

    def __init__(self, diagnostic: ProviderDiagnosticText) -> None:
        _require_publishable_diagnostic(diagnostic)
        self.diagnostic = diagnostic
        super().__init__(diagnostic)


class InterpreterTool(StrEnum):
    """The complete generic tool-name vocabulary exposed to every endpoint."""

    SUBMIT_INTERPRETATION = "submit_interpretation"
    REPORT_INTERPRETATION_PROBLEM = "report_interpretation_problem"


InterpretationAdmission = Callable[[T], Awaitable[None]]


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


async def interpret(
    *,
    source_text: UserProvidedText,
    capability: InterpretationCapability[T],
    endpoints,
    interpretation_timeout_seconds: float,
    report_endpoint_failure: Callable[[_events.InterpreterEndpointFailed], None],
    admit_interpretation: InterpretationAdmission[T] | None = None,
    provider_attempt_key: str | None = None,
    retain_interpretation: Callable[[object, asyncio.Task], None] | None = None,
    retain_diagnostic_failure: Callable[[Exception], None],
    wait_for_interpreter_retirement: Callable[[InterpreterRetirementError], Awaitable[bool]] | None = None,
) -> InterpretationResult[T]:
    """Interpret one input using the shared model owner and provider admission."""
    from provider_core.conversation import ConversationRetirementFailed, independent_interruption_failure
    from provider_core.chat_errors import ChatFailed
    from provider_core.interpreter import (
        InterpretationFailed, InterpretationInputRejected, ModelReportedInterpretationProblem, ModelWindowExpired,
    )
    import time

    if type(source_text) is not str or not source_text:
        raise TypeError("source_text must be non-empty text")
    try:
        prompt = [
            {"role": "system", "content": _read_prompt(_SYSTEM_PROMPT_PATH)},
            {"role": "user", "content": _read_prompt(capability.interpreter_prompt_path)},
            {"role": "user", "content": source_text},
        ]
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        raise InterpreterUnavailable(InterpreterUnavailableReason.PROMPT_UNAVAILABLE) from error

    owner = endpoints.new_interpretation(timeout_seconds=_require_timeout(interpretation_timeout_seconds))

    async def dispatch(name, arguments, *, not_after):
        try:
            value, verbosity = _dispatch(name, arguments, capability=capability)
            if admit_interpretation is not None:
                if time.monotonic() >= not_after:
                    raise ModelWindowExpired()
                await admit_interpretation(value)
        except _ReportedInputProblem as report:
            raise ModelReportedInterpretationProblem(
                model_summary="The previous model could not complete the interpretation."
            ) from report
        except InterpretationCandidateRejected as rejection:
            raise ToolRejected(rejection.diagnostic) from rejection
        except InterpreterProtocolError as error:
            raise ToolRejected(error.reason) from error
        return ToolFinished((value, verbosity))

    task = asyncio.create_task(contain_task_exit(owner.run, prompt, list(endpoints.tools), dispatch))
    if retain_interpretation is not None:
        retain_interpretation(owner, task)
    deferred = False

    def report_failures():
        def report(visit, failure, *, kind, reason, state=None):
            configuration_id = endpoints.identities[visit - 1][0]
            try:
                _report_endpoint_failure(
                    report_endpoint_failure, configuration_id, failure_kind=kind,
                    failure_reason=reason, failure_state=state, provider_attempt_key=provider_attempt_key,
                    diagnostic=core_failure_diagnostic(failure, maximum_chars=4096, secrets=endpoints.secrets),
                )
            except Exception as sink_failure:
                retain_diagnostic_failure(sink_failure)

        for visit, failure in owner.failures:
            if isinstance(failure, ModelReportedInterpretationProblem):
                kind, reason = "handoff", "unverified_report"
            elif type(failure) is ChatFailed and type(failure.reason) is str and failure.reason in {
                "retirement_unconfirmed", "request_limit", "request_cancelled", "exchange_failed",
                "http_status", "completion_limit", "invalid_response", "model_deadline",
            }:
                kind, reason = "model", failure.reason
            else:
                kind, reason = "model", "unavailable"
            report(visit, failure, kind=kind, reason=reason)
        for visit, turn, failure in owner.correction_failures:
            report(visit, failure, kind="correction", reason="rejected", state=f"turn_{turn}")

    async def retire_owned(native_cleanup):
        cleanup = [contain_task_exit(owner.retire)]
        if native_cleanup is not None:
            cleanup.append(asyncio.shield(native_cleanup))
        results = await asyncio.gather(*cleanup, return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        if failures:
            raise BaseExceptionGroup("Interpreter and worker cleanup did not complete.", failures)
        endpoints.release_interpretation(owner, task)

    try:
        try:
            result = await asyncio.shield(task)
        except NativeWorkerExited as error:
            deferred = True
            error.endpoint_cleanup = asyncio.create_task(contain_task_exit(retire_owned, error.cleanup))
            report_failures()
            raise
        except InterpretationFailed as error:
            report_failures()
            visited = max((visit for visit, _ in error.failures), default=0)
            attempted = tuple(identifier for identifier, _ in endpoints.identities[:visited])
            raise InterpreterUnavailable(
                InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
                attempted_configuration_ids=attempted,
            ) from error
        except InterpretationInputRejected as error:
            raise InterpreterUnavailable(InterpreterUnavailableReason.INPUT_CONTEXT_REJECTED) from error
        except asyncio.CancelledError as cancellation:
            retirement = asyncio.create_task(contain_task_exit(owner.retire))
            while not task.done() or not retirement.done():
                try:
                    await asyncio.wait({task, retirement})
                except asyncio.CancelledError:
                    continue
            deferred = owner.accepted_result is not None
            report_failures()
            if task.cancelled():
                try:
                    task.result()
                except asyncio.CancelledError as child:
                    failure = independent_interruption_failure(child)
            else:
                failure = task.exception()
            if retirement.cancelled():
                try:
                    retirement.result()
                except asyncio.CancelledError as child:
                    retirement_failure = independent_interruption_failure(child) or child
            else:
                retirement_failure = retirement.exception()
            if isinstance(failure, (NativeWorkerExited, RunnerRetirementFailed)):
                cleanup = []
                if failure.cleanup is not None:
                    cleanup.append(asyncio.shield(failure.cleanup))
                cleanup_task = asyncio.gather(*cleanup, return_exceptions=True)
                while not cleanup_task.done():
                    try:
                        await asyncio.wait({cleanup_task})
                    except asyncio.CancelledError:
                        continue
                outcomes = cleanup_task.result()
                errors = [item for item in outcomes if isinstance(item, BaseException)]
                if retirement_failure is not None:
                    errors.append(retirement_failure)
                if errors:
                    deferred = True
                    raise cancellation from BaseExceptionGroup(
                        "Interpreter cancellation cleanup failed.", [failure, *errors]
                    )
            if failure is not None and retirement_failure is not None:
                raise cancellation from BaseExceptionGroup(
                    "Interpreter cancellation retained independent failures.", [failure, retirement_failure]
                )
            if failure is not None:
                raise cancellation from failure
            if retirement_failure is not None:
                deferred = True
                raise cancellation from retirement_failure
            raise
        except RunnerRetirementFailed as error:
            deferred = True
            error.cleanup = asyncio.create_task(contain_task_exit(retire_owned, error.cleanup))
            report_failures()
            raise
        except BaseException as error:
            owned_timeout = _owned_model_timeout(owner, task, error)
            try:
                await owner.retire()
            except BaseException as cleanup:
                report_failures()
                deferred = True
                if type(error) is ConversationRetirementFailed:
                    retirement = InterpreterRetirementError(
                        core_failure_diagnostic(error, secrets=endpoints.secrets),
                        owner=owner, run_task=task, endpoints=endpoints,
                    )
                    if (owned_timeout is not None and wait_for_interpreter_retirement is not None
                            and type(cleanup) is ConversationRetirementFailed
                            and cleanup.cause is error and cleanup.interruption_cause is None
                            and await wait_for_interpreter_retirement(retirement)):
                        visit, exchange = owned_timeout
                        if (not owner.retirement_confirmed or exchange.cleanup_failures
                                or _owned_model_timeout(owner, task, error) != owned_timeout):
                            raise retirement from cleanup
                        raise InterpreterUnavailable(
                            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
                            attempted_configuration_ids=tuple(
                                name for name, _ in endpoints.identities[:visit]
                            ),
                        ) from error
                    raise retirement from BaseExceptionGroup(
                        "Interpreter retirement attempts failed.", [error, cleanup],
                    )
                raise error from cleanup
            accepted = owner.accepted_result
            if owned_timeout is not None and owner.retirement_confirmed and not owned_timeout[1].cleanup_failures:
                visit, _exchange = owned_timeout
                report_failures()
                raise InterpreterUnavailable(
                    InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
                    attempted_configuration_ids=tuple(name for name, _ in endpoints.identities[:visit]),
                ) from error
            if not isinstance(error, ConversationRetirementFailed) or accepted is None:
                report_failures()
                raise
            result = accepted
        report_failures()
        identifier, model = endpoints.identities[result.model_visit - 1]
        attempted = tuple(name for name, _ in endpoints.identities[:result.model_visit])
        value, verbosity = result.value
        return InterpretationResult(value, verbosity, identifier, model, attempted)
    finally:
        if not deferred and task.done() and owner.retirement_confirmed:
            endpoints.release_interpretation(owner, task)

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
                raise InterpreterEnvelopeError(arguments)
            try:
                verbosity = ResultVerbosity(arguments["verbosity"])
            except (ValueError, TypeError):
                raise InterpreterProtocolError(
                    "Cannot submit interpretation: verbosity must be low, medium, or max. "
                    "Use medium when the source does not request output detail."
                ) from None
            return capability.construct_interpretation(arguments["value"]), verbosity
        case InterpreterTool.REPORT_INTERPRETATION_PROBLEM if set(arguments) == {"message"}:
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
