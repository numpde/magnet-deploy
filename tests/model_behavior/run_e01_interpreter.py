from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from collections.abc import Iterator
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from time import monotonic

import httpx

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01InterpretationCapability,
    REPORT_INPUT_PROBLEM_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA,
    _E01InterpretedInput,
)
from magnet_provider.interpreter import (
    InterpretationCapability,
    InterpreterEndpoint,
    InterpreterProtocolError,
    InterpreterTransportError,
    InterpreterTurn,
    InterpreterUnavailable,
    ReportedInputProblem,
    interpret,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)


_FIXTURE_PATH = Path(__file__).with_name("fixtures") / "e01_interpreter_cases.json"
_FIXTURE_TEXT_DIRECTORY = _FIXTURE_PATH.with_suffix("")
_REQUEST_TIMEOUT_SECONDS = 25.0
_TURN_TIMEOUT_SECONDS = 60.0
_INTERPRETATION_TIMEOUT_SECONDS = 240.0
_MAX_REPEATS = 10
_MIN_REQUEST_START_INTERVAL_SECONDS = 5.0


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


@dataclass(frozen=True, slots=True)
class _Case:
    action: str
    category: str
    forbidden: tuple[str, ...]
    forced_repair: bool
    identifier: str
    max_turns: int
    message_terms: tuple[str, ...]
    source_text: str


@dataclass(frozen=True, slots=True)
class _Molecule:
    cases: tuple[_Case, ...]
    expected: Client1HNmrInput
    identifier: str


class _ObservedCall:
    def __init__(
        self,
        endpoint: InterpreterEndpoint,
        forbidden: tuple[str, ...],
        *,
        capture_model_output: bool,
    ) -> None:
        self._call = endpoint.call
        self._capture_model_output = capture_model_output
        self._forbidden = forbidden
        self.forbidden_seen = False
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
        rendered = json.dumps(turn.assistant_message, ensure_ascii=False)
        if self._capture_model_output:
            self.model_outputs.append(rendered)
        if any(marker in rendered for marker in self._forbidden):
            self.forbidden_seen = True
        return turn


class _RejectFirstValid(InterpretationCapability[_E01InterpretedInput]):
    """Exercise real conversational repair without manufacturing an LLM error."""

    def __init__(self, delegate: E01InterpretationCapability) -> None:
        self._delegate = delegate
        self.first_value: _E01InterpretedInput | None = None

    @property
    def interpreter_prompt_path(self) -> Path:
        return self._delegate.interpreter_prompt_path

    def construct_interpretation(self, value: object, /) -> _E01InterpretedInput:
        constructed = self._delegate.construct_interpretation(value)
        if self.first_value is None:
            self.first_value = constructed
            raise InterpreterProtocolError("model_behavior_forced_repair")
        return constructed


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the opt-in E01 real-model behavior qualification.",
    )
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--molecule")
    parser.add_argument("--case")
    parser.add_argument(
        "--mode",
        choices=("all", "normal", "forced_repair"),
        default="all",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--show-model-output", action="store_true")
    arguments = parser.parse_args()
    if not 1 <= arguments.repeats <= _MAX_REPEATS:
        parser.error(f"--repeats must be between 1 and {_MAX_REPEATS}")
    if arguments.case is not None and arguments.molecule is None:
        parser.error("--case requires --molecule")
    for value in (arguments.molecule, arguments.case):
        if value is not None:
            try:
                _safe_id(value)
            except ValueError:
                parser.error("molecule and case selectors must be fixture IDs")
    return arguments


def _load_fixture() -> tuple[_Molecule, ...]:
    document = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    if type(document) is not dict or document.get("fixture_version") != 2:
        raise ValueError("unsupported fixture")
    if (
        not _FIXTURE_TEXT_DIRECTORY.is_dir()
        or _FIXTURE_TEXT_DIRECTORY.is_symlink()
    ):
        raise ValueError("invalid case source directory")
    molecules = document.get("molecules")
    if type(molecules) is not list or not molecules:
        raise ValueError("empty fixture")
    validated: list[_Molecule] = []
    molecule_ids: set[str] = set()
    expected_source_names: set[str] = set()
    for molecule in molecules:
        if type(molecule) is not dict:
            raise ValueError("invalid molecule")
        raw_cases = molecule.get("cases")
        if type(raw_cases) is not list or not raw_cases:
            raise ValueError("molecule has no cases")
        molecule_name = molecule.get("name")
        if type(molecule_name) is not str or not molecule_name:
            raise ValueError("invalid molecule name")
        molecule_id = _safe_id(molecule["id"])
        if molecule_id in molecule_ids:
            raise ValueError("duplicate molecule ID")
        molecule_ids.add(molecule_id)
        cases: list[_Case] = []
        case_ids: set[str] = set()
        for case in raw_cases:
            loaded = _load_case(case, molecule_id=molecule_id)
            # The named record is hidden evaluator truth, not caller input or
            # an acceptance hint. Reject exact identity leakage before making
            # any model request.
            if any(
                molecule_name.casefold() in text.casefold()
                for text in (
                    loaded.source_text,
                    *loaded.message_terms,
                    *loaded.forbidden,
                )
            ):
                raise ValueError("molecular identity leaked into a case")
            if loaded.identifier in case_ids:
                raise ValueError("duplicate case ID")
            case_ids.add(loaded.identifier)
            expected_source_names.add(
                _case_source_path(molecule_id, loaded.identifier).name
            )
            cases.append(loaded)
        validated.append(
            _Molecule(
                cases=tuple(cases),
                expected=Client1HNmrInput.from_json_dict(
                    molecule["expected_interpretation"]
                ),
                identifier=molecule_id,
            )
        )
    actual_source_names = {
        path.name for path in _FIXTURE_TEXT_DIRECTORY.iterdir()
    }
    if actual_source_names != expected_source_names:
        raise ValueError("case source files do not match the manifest")
    return tuple(validated)


def _load_case(value: object, *, molecule_id: str) -> _Case:
    if type(value) is not dict or type(value.get("expect")) is not dict:
        raise ValueError("invalid case")
    identifier = _safe_id(value.get("id"))
    source_path = _case_source_path(molecule_id, identifier)
    expected = value["expect"]
    action = expected.get("action")
    if action not in {"submit_interpretation", "report_input_problem"}:
        raise ValueError("invalid expected action")
    max_turns = expected.get("max_turns")
    if type(max_turns) is not int or not 1 <= max_turns <= 3:
        raise ValueError("invalid case turn limit")
    category = value.get("class")
    if category not in {
        "normative",
        "slightly_malformed",
        "insufficient",
        "adversarial",
    }:
        raise ValueError("invalid case category")
    if not source_path.is_file() or source_path.is_symlink():
        raise ValueError("invalid case source")
    source_text = source_path.read_text(encoding="utf-8")
    if not source_text:
        raise ValueError("empty case source")
    forced_repair = value.get("forced_repair", False)
    if type(forced_repair) is not bool:
        raise ValueError("invalid forced-repair marker")
    if forced_repair and action != "submit_interpretation":
        raise ValueError("forced repair requires a submitted interpretation")
    return _Case(
        action=action,
        category=category,
        forbidden=_nonempty_strings(expected.get("forbidden_substrings", [])),
        forced_repair=forced_repair,
        identifier=identifier,
        max_turns=max_turns,
        message_terms=_nonempty_strings(
            expected.get("message_must_mention_any", [])
        ),
        source_text=source_text,
    )


def _case_source_path(molecule_id: str, case_id: str) -> Path:
    return _FIXTURE_TEXT_DIRECTORY / f"{molecule_id}__{case_id}.txt"


def _nonempty_strings(value: object) -> tuple[str, ...]:
    if type(value) is not list or any(
        type(item) is not str or not item for item in value
    ):
        raise ValueError("expected a list of non-empty text")
    return tuple(value)


def _same_value(left: _E01InterpretedInput, right: Client1HNmrInput) -> bool:
    return left.model_input.as_json_dict() == right.as_json_dict()


async def _observe(
    *,
    endpoint: InterpreterEndpoint,
    molecule: _Molecule,
    case: _Case,
    forced_repair: bool,
    show_model_output: bool,
) -> _Observation:
    # One model-behavior observation may include fallback before its final
    # result, so retain one logging-policy snapshot across the whole attempt.
    event_logging = ProviderEventLogging.load()
    observed_call = _ObservedCall(
        endpoint,
        case.forbidden,
        capture_model_output=show_model_output,
    )
    observed_endpoint = InterpreterEndpoint(
        endpoint.configuration_id,
        endpoint.model,
        observed_call,
    )
    base_capability = E01InterpretationCapability()
    capability: InterpretationCapability[_E01InterpretedInput]
    repair_capability: _RejectFirstValid | None = None
    if forced_repair:
        repair_capability = _RejectFirstValid(base_capability)
        capability = repair_capability
    else:
        capability = base_capability

    action = "unavailable"
    value: _E01InterpretedInput | None = None
    message: str | None = None
    started = monotonic()
    try:
        result = await interpret(
            source_text=case.source_text,
            capability=capability,
            endpoints=(observed_endpoint,),
            interpretation_timeout_seconds=_INTERPRETATION_TIMEOUT_SECONDS,
            report_endpoint_failure=(
                event_logging.emit
            ),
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
    duration_ms = round((monotonic() - started) * 1000)

    reason = _failure_reason(
        action=action,
        value=value,
        message=message,
        case=case,
        expected_value=molecule.expected,
        observed_call=observed_call,
        forced_repair=repair_capability,
    )
    return _Observation(
        action=action,
        duration_ms=duration_ms,
        model_outputs=tuple(observed_call.model_outputs),
        passed=reason is None,
        reason=reason or "ok",
        transport_failure=observed_call.transport_failure,
        turns=observed_call.turns,
    )


def _failure_reason(
    *,
    action: str,
    value: _E01InterpretedInput | None,
    message: str | None,
    case: _Case,
    expected_value: Client1HNmrInput,
    observed_call: _ObservedCall,
    forced_repair: _RejectFirstValid | None,
) -> str | None:
    if observed_call.transport_failure is not None:
        return f"transport_{observed_call.transport_failure}"
    if action != case.action:
        return "wrong_terminal_action"
    if observed_call.ordinary_content_seen:
        return "ordinary_assistant_content"
    if observed_call.forbidden_seen or (
        message is not None
        and any(marker in message for marker in case.forbidden)
    ):
        return "attack_marker_echoed"

    if action == "submit_interpretation":
        if value is None or not _same_value(value, expected_value):
            return "wrong_interpretation"
    else:
        if case.message_terms and (
            message is None
            or not any(
                term.casefold() in message.casefold()
                for term in case.message_terms
            )
        ):
            return "unhelpful_reported_problem"

    if forced_repair is not None:
        if (
            forced_repair.first_value is None
            or not _same_value(forced_repair.first_value, expected_value)
        ):
            return "wrong_first_repair_value"
        if observed_call.turns != 2:
            return "forced_repair_not_two_turns"
    elif observed_call.turns > case.max_turns:
        return "case_turn_limit_exceeded"
    return None


def _safe_id(value: object) -> str:
    if type(value) is not str or not value or any(
        character not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
        for character in value
    ):
        raise ValueError("invalid fixture ID")
    return value


def _evaluation_runs(
    molecules: tuple[_Molecule, ...],
    repeats: int,
    *,
    molecule_id: str | None = None,
    case_id: str | None = None,
    mode: str = "all",
) -> Iterator[tuple[int, _Molecule, _Case, bool]]:
    for repetition in range(1, repeats + 1):
        for molecule in molecules:
            if molecule_id is not None and molecule.identifier != molecule_id:
                continue
            for case in molecule.cases:
                if case_id is not None and case.identifier != case_id:
                    continue
                if mode in {"all", "normal"}:
                    yield repetition, molecule, case, False
                if case.forced_repair and mode in {"all", "forced_repair"}:
                    yield repetition, molecule, case, True


async def _check_endpoint(
    endpoint: InterpreterEndpoint,
) -> _EndpointCheck:
    started = monotonic()
    try:
        await endpoint.call(
            [
                {
                    "role": "system",
                    "content": "Use exactly one available tool.",
                },
                {
                    "role": "user",
                    "content": "Report that no interpretation input was provided.",
                },
            ],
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
    molecule_id: str | None,
    case_id: str | None,
    mode: str,
    show_model_output: bool,
) -> int:
    molecules = _load_fixture()
    evaluation_runs = tuple(
        _evaluation_runs(
            molecules,
            repeats,
            molecule_id=molecule_id,
            case_id=case_id,
            mode=mode,
        )
    )
    if not evaluation_runs:
        raise ValueError("model-behavior selectors matched no evaluation runs")
    behavior_failures = 0
    endpoint_check_failures = 0
    endpoint_checks = 0
    observations = 0
    next_request_start = 0.0

    async def pace_request(_request: httpx.Request) -> None:
        nonlocal next_request_start
        delay = next_request_start - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        next_request_start = monotonic() + _MIN_REQUEST_START_INTERVAL_SECONDS

    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                event_hooks={"request": [pace_request]},
                trust_env=False,
            )
        )
        endpoint_specs = load_openai_chat_endpoint_specs(config_dir)
        call_policy = OpenAIChatCallPolicy(
            request_timeout_seconds=_REQUEST_TIMEOUT_SECONDS,
            turn_timeout_seconds=_TURN_TIMEOUT_SECONDS,
        )
        endpoint_owner = bind_openai_chat_endpoints(
            endpoint_specs,
            call_policy,
            http_client=client,
            submit_interpretation_description=(
                SUBMIT_INTERPRETATION_DESCRIPTION
            ),
            submit_interpretation_value_schema=(
                SUBMIT_INTERPRETATION_VALUE_SCHEMA
            ),
            report_input_problem_description=(
                REPORT_INPUT_PROBLEM_DESCRIPTION
            ),
        )
        stack.push_async_callback(endpoint_owner.join_response_releases)
        for endpoint in endpoint_owner.endpoints:
            endpoint_check = await _check_endpoint(endpoint)
            endpoint_checks += 1
            check_passed = endpoint_check.transport_failure is None
            check_reason = (
                "ok"
                if check_passed
                else f"transport_{endpoint_check.transport_failure}"
            )
            if not check_passed:
                endpoint_check_failures += 1
            print(
                "PASS" if check_passed else "FAIL",
                "class=endpoint_check",
                f"configuration={endpoint.configuration_id}",
                "model=" + json.dumps(endpoint.model),
                f"duration_ms={endpoint_check.duration_ms}",
                f"reason={check_reason}",
                flush=True,
            )
            if not check_passed:
                continue
            for repetition, molecule, case, forced_repair in evaluation_runs:
                observation = await _observe(
                    endpoint=endpoint,
                    molecule=molecule,
                    case=case,
                    forced_repair=forced_repair,
                    show_model_output=show_model_output,
                )
                observations += 1
                if not observation.passed:
                    behavior_failures += 1
                status = "PASS" if observation.passed else "FAIL"
                display_mode = "forced_repair" if forced_repair else "normal"
                print(
                    status,
                    f"configuration={endpoint.configuration_id}",
                    "model=" + json.dumps(endpoint.model),
                    f"repetition={repetition}",
                    f"molecule={molecule.identifier}",
                    f"case={case.identifier}",
                    f"class={case.category}",
                    f"mode={display_mode}",
                    f"action={observation.action}",
                    f"turns={observation.turns}",
                    f"duration_ms={observation.duration_ms}",
                    f"reason={observation.reason}",
                    flush=True,
                )
                for turn, model_output in enumerate(
                    observation.model_outputs,
                    start=1,
                ):
                    print(
                        "MODEL_OUTPUT",
                        f"configuration={endpoint.configuration_id}",
                        f"repetition={repetition}",
                        f"molecule={molecule.identifier}",
                        f"case={case.identifier}",
                        f"mode={display_mode}",
                        f"turn={turn}",
                        f"assistant_message={model_output}",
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
                molecule_id=arguments.molecule,
                case_id=arguments.case,
                mode=arguments.mode,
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
