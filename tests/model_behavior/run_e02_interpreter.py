from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from time import monotonic

import httpx

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.interpreter import (
    InterpreterEndpoint,
    InterpreterProtocolError,
    InterpreterTransportError,
    InterpreterTurn,
    InterpreterUnavailable,
    ReportedInputProblem,
    interpret,
)
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_02_ch_nmrexp.processor import (
    InterpretationCapability,
    REPORT_INPUT_PROBLEM_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA,
)


_FIXTURE_PATH = Path(__file__).with_name("fixtures") / "e02_interpreter_cases.json"
_FIXTURE_TEXT_DIRECTORY = _FIXTURE_PATH.with_suffix("")
_REQUEST_TIMEOUT_SECONDS = 25.0
_TURN_TIMEOUT_SECONDS = 60.0
_INTERPRETATION_TIMEOUT_SECONDS = 240.0
_MAX_REPEATS = 10
_MIN_REQUEST_START_INTERVAL_SECONDS = 5.0
_ZERO_J_COUPLING_MESSAGE_PATTERNS = (
    re.compile(
        r"\bj(?:[- ]coupling)?\s*(?:=|is|of)\s*[+-]?0(?:\.0+)?(?![\d.])",
        re.IGNORECASE,
    ),
    re.compile(r"\bzero\s+j(?:-|\s+)coupling\b", re.IGNORECASE),
    re.compile(
        r"\bj(?:-|\s+)coupling\s+(?:is|of)\s+zero\b",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True, slots=True)
class _Case:
    action: str
    category: str
    expected: ClientNmrInput | None
    identifier: str
    max_turns: int
    reported_problem_reason: str | None
    source_text: str


@dataclass(frozen=True, slots=True)
class _EndpointCheck:
    duration_ms: int
    transport_failure: str | None


@dataclass(frozen=True, slots=True)
class _Observation:
    action: str
    duration_ms: int
    model_outputs: tuple[str, ...]
    passed: bool
    reason: str
    transport_failure: str | None
    turns: int


class _ObservedCall:
    def __init__(
        self,
        endpoint: InterpreterEndpoint,
        *,
        capture_model_output: bool,
    ) -> None:
        self._call = endpoint.call
        self._capture_model_output = capture_model_output
        self.model_outputs: list[str] = []
        self.ordinary_content_seen = False
        self.transport_failure: str | None = None
        self.turns = 0

    async def __call__(self, prompt: list[dict[str, object]]) -> InterpreterTurn:
        self.turns += 1
        try:
            turn = await self._call(prompt)
        except InterpreterTransportError as error:
            self.transport_failure = error.reason
            raise
        content = turn.assistant_message.get("content")
        if content not in (None, ""):
            self.ordinary_content_seen = True
        if self._capture_model_output:
            self.model_outputs.append(
                json.dumps(turn.assistant_message, ensure_ascii=False)
            )
        return turn


def _safe_id(value: object) -> str:
    if type(value) is not str or not value or any(
        character not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
        for character in value
    ):
        raise ValueError("invalid fixture ID")
    return value


def _load_fixture() -> tuple[_Case, ...]:
    document = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    if type(document) is not dict or document.get("fixture_version") != 1:
        raise ValueError("unsupported fixture")
    if (
        not _FIXTURE_TEXT_DIRECTORY.is_dir()
        or _FIXTURE_TEXT_DIRECTORY.is_symlink()
    ):
        raise ValueError("invalid case source directory")
    raw_cases = document.get("cases")
    if type(raw_cases) is not list or not raw_cases:
        raise ValueError("empty fixture")
    cases: list[_Case] = []
    case_ids: set[str] = set()
    expected_source_names: set[str] = set()
    for raw_case in raw_cases:
        if type(raw_case) is not dict or type(raw_case.get("expect")) is not dict:
            raise ValueError("invalid case")
        identifier = _safe_id(raw_case.get("id"))
        if identifier in case_ids:
            raise ValueError("duplicate case ID")
        case_ids.add(identifier)
        source_path = _FIXTURE_TEXT_DIRECTORY / f"{identifier}.txt"
        if not source_path.is_file() or source_path.is_symlink():
            raise ValueError("invalid case source")
        source_text = source_path.read_text(encoding="utf-8")
        if not source_text:
            raise ValueError("empty case source")
        expected_source_names.add(source_path.name)
        expect = raw_case["expect"]
        action = expect.get("action")
        if action not in {"submit_interpretation", "report_input_problem"}:
            raise ValueError("invalid expected action")
        max_turns = expect.get("max_turns")
        if type(max_turns) is not int or not 1 <= max_turns <= 3:
            raise ValueError("invalid case turn limit")
        raw_expected = raw_case.get("expected_interpretation")
        if action == "submit_interpretation":
            if type(raw_expected) is not dict:
                raise ValueError("submitted case requires expected interpretation")
            expected = ClientNmrInput.from_json_dict(raw_expected)
            reported_problem_reason = None
        else:
            if raw_expected is not None:
                raise ValueError("reported problem cannot have an interpretation")
            expected = None
            reported_problem_reason = expect.get("reported_problem_reason")
            if reported_problem_reason != "zero_j_coupling":
                raise ValueError("invalid reported problem reason")
        category = raw_case.get("class")
        if category not in {"normative", "unsupported"}:
            raise ValueError("invalid case category")
        cases.append(
            _Case(
                action=action,
                category=category,
                expected=expected,
                identifier=identifier,
                max_turns=max_turns,
                reported_problem_reason=reported_problem_reason,
                source_text=source_text,
            )
        )
    actual_source_names = {
        path.name for path in _FIXTURE_TEXT_DIRECTORY.iterdir()
    }
    if actual_source_names != expected_source_names:
        raise ValueError("case source files do not match the manifest")
    return tuple(cases)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the opt-in E02 real-model behavior qualification.",
    )
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--case")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--show-model-output", action="store_true")
    arguments = parser.parse_args()
    if not 1 <= arguments.repeats <= _MAX_REPEATS:
        parser.error(f"--repeats must be between 1 and {_MAX_REPEATS}")
    if arguments.case is not None:
        try:
            _safe_id(arguments.case)
        except ValueError:
            parser.error("case selector must be a fixture ID")
    return arguments


def _failure_reason(
    *,
    action: str,
    value: ClientNmrInput | None,
    message: str | None,
    case: _Case,
    observed_call: _ObservedCall,
) -> str | None:
    if observed_call.transport_failure is not None:
        return f"transport_{observed_call.transport_failure}"
    if action != case.action:
        return "wrong_terminal_action"
    if observed_call.ordinary_content_seen:
        return "ordinary_assistant_content"
    if action == "submit_interpretation":
        if value is None or case.expected is None:
            return "missing_interpretation"
        if value.as_json_dict() != case.expected.as_json_dict():
            return "wrong_interpretation"
    else:
        if case.reported_problem_reason != "zero_j_coupling":
            raise ValueError("unsupported reported problem reason")
        if message is None or not any(
            pattern.search(message)
            for pattern in _ZERO_J_COUPLING_MESSAGE_PATTERNS
        ):
            return "unhelpful_reported_problem"
    if observed_call.turns > case.max_turns:
        return "case_turn_limit_exceeded"
    return None


async def _observe(
    *,
    endpoint: InterpreterEndpoint,
    case: _Case,
    show_model_output: bool,
) -> _Observation:
    observed_call = _ObservedCall(
        endpoint,
        capture_model_output=show_model_output,
    )
    observed_endpoint = InterpreterEndpoint(
        endpoint.configuration_id,
        endpoint.model,
        observed_call,
    )
    action = "unavailable"
    value: ClientNmrInput | None = None
    message: str | None = None
    started = monotonic()
    try:
        result = await interpret(
            source_text=case.source_text,
            capability=InterpretationCapability(),
            endpoints=(observed_endpoint,),
            interpretation_timeout_seconds=_INTERPRETATION_TIMEOUT_SECONDS,
            report_endpoint_failure=ProviderEventLogging.load().emit,
        )
        action = "submit_interpretation"
        value = result.value
    except ReportedInputProblem as problem:
        action = "report_input_problem"
        message = problem.message
    except InterpreterUnavailable:
        pass
    except Exception as error:
        return _Observation(
            action="error",
            duration_ms=round((monotonic() - started) * 1000),
            model_outputs=tuple(observed_call.model_outputs),
            passed=False,
            reason=f"unexpected_{type(error).__name__}",
            transport_failure=None,
            turns=observed_call.turns,
        )
    reason = _failure_reason(
        action=action,
        value=value,
        message=message,
        case=case,
        observed_call=observed_call,
    )
    return _Observation(
        action=action,
        duration_ms=round((monotonic() - started) * 1000),
        model_outputs=tuple(observed_call.model_outputs),
        passed=reason is None,
        reason=reason or "ok",
        transport_failure=observed_call.transport_failure,
        turns=observed_call.turns,
    )


async def _check_endpoint(endpoint: InterpreterEndpoint) -> _EndpointCheck:
    started = monotonic()
    try:
        await endpoint.call(
            [
                {"role": "system", "content": "Use exactly one available tool."},
                {
                    "role": "user",
                    "content": "Report that no interpretation input was provided.",
                },
            ]
        )
    except InterpreterTransportError as error:
        return _EndpointCheck(
            duration_ms=round((monotonic() - started) * 1000),
            transport_failure=error.reason,
        )
    return _EndpointCheck(
        duration_ms=round((monotonic() - started) * 1000),
        transport_failure=None,
    )


async def _run(
    config_dir: Path,
    repeats: int,
    *,
    case_id: str | None,
    show_model_output: bool,
) -> int:
    cases = tuple(
        case
        for case in _load_fixture()
        if case_id is None or case.identifier == case_id
    )
    if not cases:
        raise ValueError("case selector matched no evaluation runs")
    next_request_start = 0.0

    async def pace_request(_request: httpx.Request) -> None:
        nonlocal next_request_start
        delay = next_request_start - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        next_request_start = monotonic() + _MIN_REQUEST_START_INTERVAL_SECONDS

    endpoint_checks = 0
    endpoint_check_failures = 0
    observations = 0
    behavior_failures = 0
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                event_hooks={"request": [pace_request]},
                trust_env=False,
            )
        )
        endpoints = bind_openai_chat_endpoints(
            load_openai_chat_endpoint_specs(config_dir),
            OpenAIChatCallPolicy(
                request_timeout_seconds=_REQUEST_TIMEOUT_SECONDS,
                turn_timeout_seconds=_TURN_TIMEOUT_SECONDS,
            ),
            http_client=client,
            submit_interpretation_description=SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_value_schema=SUBMIT_INTERPRETATION_VALUE_SCHEMA,
            report_input_problem_description=REPORT_INPUT_PROBLEM_DESCRIPTION,
        )
        stack.push_async_callback(endpoints.join_response_releases)
        for endpoint in endpoints.endpoints:
            check = await _check_endpoint(endpoint)
            endpoint_checks += 1
            check_passed = check.transport_failure is None
            if not check_passed:
                endpoint_check_failures += 1
            print(
                "PASS" if check_passed else "FAIL",
                "class=endpoint_check",
                f"configuration={endpoint.configuration_id}",
                "model=" + json.dumps(endpoint.model),
                f"duration_ms={check.duration_ms}",
                "reason=" + (
                    "ok"
                    if check_passed
                    else f"transport_{check.transport_failure}"
                ),
                flush=True,
            )
            if not check_passed:
                continue
            for repetition in range(1, repeats + 1):
                for case in cases:
                    observation = await _observe(
                        endpoint=endpoint,
                        case=case,
                        show_model_output=show_model_output,
                    )
                    observations += 1
                    if not observation.passed:
                        behavior_failures += 1
                    print(
                        "PASS" if observation.passed else "FAIL",
                        f"configuration={endpoint.configuration_id}",
                        "model=" + json.dumps(endpoint.model),
                        f"repetition={repetition}",
                        f"case={case.identifier}",
                        f"class={case.category}",
                        f"action={observation.action}",
                        f"turns={observation.turns}",
                        f"duration_ms={observation.duration_ms}",
                        f"reason={observation.reason}",
                        flush=True,
                    )
                    for turn, output in enumerate(
                        observation.model_outputs,
                        start=1,
                    ):
                        print(
                            "MODEL_OUTPUT",
                            f"configuration={endpoint.configuration_id}",
                            f"repetition={repetition}",
                            f"case={case.identifier}",
                            f"turn={turn}",
                            f"assistant_message={output}",
                            flush=True,
                        )
                    if observation.transport_failure is not None:
                        break
    print(
        f"SUMMARY endpoint_checks={endpoint_checks} "
        f"endpoint_check_failures={endpoint_check_failures} "
        f"observations={observations} behavior_failures={behavior_failures}",
        flush=True,
    )
    return 1 if endpoint_check_failures or behavior_failures else 0


def main() -> int:
    arguments = _arguments()
    try:
        return asyncio.run(
            _run(
                arguments.config_dir,
                arguments.repeats,
                case_id=arguments.case,
                show_model_output=arguments.show_model_output,
            )
        )
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(
            f"model-behavior setup failed: {type(error).__name__}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
