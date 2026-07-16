"""Generic two-tool interpretation with one bounded protocol repair."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypeVar

from magnet_provider.controller import AnalysisFailed, ControllerValueError

T = TypeVar("T")
REPORTED_INPUT_PROBLEM_CODE = "interpretation_rejected"


class InterpreterProtocolError(ValueError):
    """A model response did not satisfy the generic tool contract."""


class InterpreterTransportError(RuntimeError):
    """The injected model transport could not return one complete response."""


class InterpreterUnavailable(RuntimeError):
    """Interpretation did not produce a trustworthy terminal answer."""


class ReportedInputProblem(ValueError):
    """The model completed interpretation by explaining a caller problem."""

    def __init__(self, message: str) -> None:
        self.message = message
        # The public message may quote caller input. Keep it available only for
        # the deliberate failure projection, not incidental exception logging.
        super().__init__("reported_input_problem")


class InterpreterTool(StrEnum):
    """The complete generic tool-name vocabulary exposed by a transport."""

    SUBMIT_INTERPRETATION = "submit_interpretation"
    REPORT_INPUT_PROBLEM = "report_input_problem"


@dataclass(frozen=True, slots=True)
class InterpreterToolInvocation:
    """One transport-parsed tool invocation; generic dispatch validates it."""

    name: object
    arguments: object


class InterpretationCapability(Protocol[T]):
    @property
    def system_prompt(self) -> str: ...

    def construct_interpretation(self, value: object, /) -> T: ...


InterpreterCall = Callable[
    [str, str, bool],
    Awaitable[InterpreterToolInvocation],
]


async def interpret(
    *,
    source_text: str,
    capability: InterpretationCapability[T],
    call: InterpreterCall,
) -> T:
    """Return one typed interpretation or one classified terminal failure."""

    if type(source_text) is not str or not source_text:
        raise TypeError("source_text must be non-empty text")
    prompt = capability.system_prompt
    if type(prompt) is not str or not prompt:
        raise TypeError("capability.system_prompt must be non-empty text")
    if not callable(call):
        raise TypeError("call must be callable")

    # Repair is a second model call only after a structurally invalid response.
    # Transport failure stops immediately; repeating it here would be an
    # availability retry, which belongs to the outer lifecycle policy.
    for repair in (False, True):
        try:
            return await _interpret_once(
                prompt=prompt,
                source_text=source_text,
                repair=repair,
                capability=capability,
                call=call,
            )
        except InterpreterProtocolError:
            continue
        except InterpreterTransportError:
            break
    raise InterpreterUnavailable() from None


async def _interpret_once(
    *,
    prompt: str,
    source_text: str,
    repair: bool,
    capability: InterpretationCapability[T],
    call: InterpreterCall,
) -> T:
    invocation = await call(prompt, source_text, repair)
    if type(invocation) is not InterpreterToolInvocation:
        raise InterpreterProtocolError("invalid_tool_invocation_type")
    if type(invocation.name) is not str or type(invocation.arguments) is not dict:
        raise InterpreterProtocolError("invalid_tool_invocation_fields")
    return _dispatch(
        invocation.name,
        invocation.arguments,
        capability=capability,
    )


def _dispatch(
    name: str,
    arguments: dict[str, object],
    *,
    capability: InterpretationCapability[T],
) -> T:
    match name:
        case InterpreterTool.SUBMIT_INTERPRETATION if set(arguments) == {"value"}:
            return capability.construct_interpretation(arguments["value"])
        case InterpreterTool.REPORT_INPUT_PROBLEM if set(arguments) == {"message"}:
            message = arguments["message"]
            if type(message) is not str:
                raise InterpreterProtocolError("unexpected_tool_invocation")
            _validate_reported_problem(message)
            raise ReportedInputProblem(message)
        case _:
            raise InterpreterProtocolError("unexpected_tool_invocation")


def _validate_reported_problem(message: str) -> None:
    """Apply the one generic public-failure contract before accepting a report."""

    try:
        AnalysisFailed(REPORTED_INPUT_PROBLEM_CODE, message)
    except ControllerValueError:
        raise InterpreterProtocolError("invalid_reported_input_problem") from None
