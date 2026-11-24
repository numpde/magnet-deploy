from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Iterator
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path, PurePosixPath
import sys
from time import monotonic
from typing import cast


from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from provider_core.result_verbosity import ResultVerbosity
from provider_core.chat import ChatEndpointFactory
from provider_core.chat_errors import ChatFailed
from provider_core.interpreter import Interpreter, ModelReportedInterpretationProblem
from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.interpreter import (
    InterpretationCapability,
    InterpreterProtocolError,
    InterpreterUnavailable,
    _ReportedInputProblem,
    interpret,
)
from magnet_provider.openai_chat_interpreter import INTERPRETATION_LIMITS
from magnet_provider.openai_chat_interpreter import (
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01InterpretationCapability,
    REPORT_INTERPRETATION_PROBLEM_DESCRIPTION as E01_REPORT_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION as E01_SUBMIT_DESCRIPTION,
    SUBMIT_INTERPRETATION_STRICT as E01_SUBMIT_STRICT,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA as E01_SUBMIT_SCHEMA,
)
from magnet_provider_bindings.e_02_ch_nmrexp.processor import (
    InterpretationCapability as E02InterpretationCapability,
    REPORT_INTERPRETATION_PROBLEM_DESCRIPTION as E02_REPORT_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION as E02_SUBMIT_DESCRIPTION,
    SUBMIT_INTERPRETATION_STRICT as E02_SUBMIT_STRICT,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA as E02_SUBMIT_SCHEMA,
)
from magnet_provider_bindings.g_01_nmr_forward.processor import (
    InterpretationCapability as G01InterpretationCapability,
    REPORT_INTERPRETATION_PROBLEM_DESCRIPTION as G01_REPORT_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION as G01_SUBMIT_DESCRIPTION,
    SUBMIT_INTERPRETATION_STRICT as G01_SUBMIT_STRICT,
    submit_interpretation_value_schema as g01_submit_schema,
)


_FIXTURE_ROOT = Path(__file__).with_name("fixtures")
_FIXTURE_PATH = _FIXTURE_ROOT / "interpreter_cases.json"
_SOURCE_DIRECTORIES = {
    "e01_interpreter_cases",
    "e02_interpreter_cases",
    "g01_interpreter_cases",
}
_INTERPRETATION_TIMEOUT_SECONDS = 240
_MAX_REPEATS = 10
_MAX_TRANSCRIPT_CHARS = 1024 * 1024
_MIN_REQUEST_START_INTERVAL_SECONDS = 5.0
_IMPLEMENTATIONS = {"e01", "e02", "g01"}
_ACTIONS = {"submit_interpretation", "report_input_problem"}
_CATEGORIES = {
    "normative",
    "slightly_malformed",
    "insufficient",
    "adversarial",
    "unsupported",
}


@dataclass(frozen=True, slots=True)
class _Binding:
    capability_factory: Callable[[], InterpretationCapability[object]]
    implementation: str
    report_description: str
    submit_description: str
    submit_strict: bool
    submit_schema: dict[str, object]


@dataclass(frozen=True, slots=True)
class _Variant:
    action: str
    category: str
    expected: Client1HNmrInput | ClientNmrInput | ForwardInput | None
    forbidden: tuple[str, ...]
    forced_repair: bool
    implementation: str
    max_turns: int
    message_terms: tuple[str, ...]
    scenario_id: str
    source_text: str
    verbosity: ResultVerbosity = ResultVerbosity.MEDIUM


@dataclass(frozen=True, slots=True)
class _Scenario:
    identifier: str
    variants: dict[str, _Variant]


@dataclass(frozen=True, slots=True)
class _Evaluation:
    mode: str
    variant: _Variant


@dataclass(frozen=True, slots=True)
class _EndpointCheck:
    duration_ms: int
    transport_failure: str | None


@dataclass(frozen=True, slots=True)
class _Observation:
    action: str
    constructor_attempts: int
    constructor_rejections: int
    duration_ms: int
    injected_rejections: int
    message: str | None
    model_outputs: tuple[str, ...]
    passed: bool
    reason: str
    transport_failure: str | None
    turns: int
    value: object | None


class _RequestPacer:
    """Space test requests without dispatching after the model deadline."""

    def __init__(self):
        self.next_start = 0.0

    async def wait(self, not_after):
        now = monotonic()
        delay = max(0.0, self.next_start - now)
        if now + delay >= not_after:
            raise ChatFailed("model_deadline", "Model window expired before the paced request.")
        if delay:
            await asyncio.sleep(delay)
        now = monotonic()
        if now >= not_after:
            raise ChatFailed("model_deadline", "Model window expired before the paced request.")
        self.next_start = now + _MIN_REQUEST_START_INTERVAL_SECONDS


class _ObservedCall:
    def __init__(
        self,
        endpoint,
        forbidden: tuple[str, ...],
        *,
        capture_model_output: bool,
        secrets: tuple[str, ...] = (),
    ) -> None:
        self._endpoint = endpoint
        self._capture_model_output = capture_model_output
        self._secrets = secrets
        self._forbidden = forbidden
        self.forbidden_seen = False
        self.model_outputs: list[str] = []
        self.ordinary_content_seen = False
        self.transport_failure: str | None = None
        self.turns = 0

    def bind(self, endpoint):
        self._endpoint = endpoint
        return self

    @property
    def identity(self):
        return self._endpoint.identity

    @property
    def retirement_confirmed(self):
        return self._endpoint.retirement_confirmed

    async def retire(self):
        await self._endpoint.retire()

    async def complete(self, prompt: list[dict[str, object]], tools, *, not_after) -> dict[str, object]:
        if self._capture_model_output:
            transcript = {"request_messages": deepcopy(prompt)}
            self.model_outputs.append(self._render_transcript(transcript))
        try:
            message = await self._endpoint.complete(prompt, tools, not_after=not_after)
        except ChatFailed as error:
            if error.reason != "model_deadline":
                self.transport_failure = error.reason
            raise
        self.transport_failure = None
        self.turns += 1
        content = message.get("content")
        if content not in (None, ""):
            self.ordinary_content_seen = True
        rendered = json.dumps(message, ensure_ascii=False)
        if any(marker in rendered for marker in self._forbidden):
            self.forbidden_seen = True
        if self._capture_model_output:
            transcript["assistant_message"] = message
            self.model_outputs[-1] = self._render_transcript(transcript)
        return message

    def _render_transcript(self, transcript) -> str:
        # These are the existing JSON message carriers, not arbitrary objects.
        # Redact text before encoding so credential patterns cannot consume the
        # surrounding diagnostic structure.
        def redact(value):
            if type(value) is str:
                return diagnostic_text(value, secrets=self._secrets,
                                       maximum_chars=_MAX_TRANSCRIPT_CHARS)
            if type(value) is list:
                return [redact(item) for item in value]
            if type(value) is dict:
                return {key: redact(item) for key, item in value.items()}
            return value

        rendered = json.dumps(redact(transcript), ensure_ascii=False)
        if len(rendered) > _MAX_TRANSCRIPT_CHARS:
            marker = "... [truncated]"
            rendered = rendered[:_MAX_TRANSCRIPT_CHARS - len(marker)] + marker
        return rendered


class _ObservedCapability(InterpretationCapability[object]):
    def __init__(
        self,
        delegate: InterpretationCapability[object],
        *,
        inject_rejection: bool,
    ) -> None:
        self._delegate = delegate
        self._inject_rejection = inject_rejection
        self.constructor_attempts = 0
        self.constructor_rejections = 0
        self.first_constructed: object | None = None
        self.injected_rejections = 0

    @property
    def interpreter_prompt_path(self) -> Path:
        return self._delegate.interpreter_prompt_path

    def construct_interpretation(self, value: object, /) -> object:
        self.constructor_attempts += 1
        try:
            constructed = self._delegate.construct_interpretation(value)
        except InterpreterProtocolError:
            self.constructor_rejections += 1
            raise
        if self._inject_rejection and self.injected_rejections == 0:
            self.first_constructed = constructed
            self.injected_rejections += 1
            raise InterpreterProtocolError("model_behavior_forced_repair")
        return constructed


def _binding(implementation: str) -> _Binding:
    if implementation == "e01":
        return _Binding(
            capability_factory=lambda: cast(
                InterpretationCapability[object],
                E01InterpretationCapability(),
            ),
            implementation=implementation,
            report_description=E01_REPORT_DESCRIPTION,
            submit_description=E01_SUBMIT_DESCRIPTION,
            submit_strict=E01_SUBMIT_STRICT,
            submit_schema=E01_SUBMIT_SCHEMA,
        )
    if implementation == "e02":
        return _Binding(
            capability_factory=lambda: cast(
                InterpretationCapability[object],
                E02InterpretationCapability(),
            ),
            implementation=implementation,
            report_description=E02_REPORT_DESCRIPTION,
            submit_description=E02_SUBMIT_DESCRIPTION,
            submit_strict=E02_SUBMIT_STRICT,
            submit_schema=E02_SUBMIT_SCHEMA,
        )
    if implementation == "g01":
        return _Binding(
            capability_factory=lambda: cast(InterpretationCapability[object], G01InterpretationCapability()),
            implementation=implementation,
            report_description=G01_REPORT_DESCRIPTION,
            submit_description=G01_SUBMIT_DESCRIPTION,
            submit_strict=G01_SUBMIT_STRICT,
            submit_schema=g01_submit_schema(),
        )
    raise ValueError("implementation must be e01, e02 or g01")


def _safe_id(value: object) -> str:
    if type(value) is not str or not value or any(
        character not in "abcdefghijklmnopqrstuvwxyz0123456789_-"
        for character in value
    ):
        raise ValueError("invalid fixture ID")
    return value


def _nonempty_text(value: object, *, name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"invalid {name}")
    return value


def _text_list(value: object, *, name: str) -> tuple[str, ...]:
    if type(value) is not list or any(
        type(item) is not str or not item for item in value
    ):
        raise ValueError(f"invalid {name}")
    return tuple(value)


def _source_text(value: object) -> tuple[str, str]:
    if type(value) is not str:
        raise ValueError("invalid source file")
    relative = PurePosixPath(value)
    if (
        relative.is_absolute()
        or len(relative.parts) != 2
        or relative.parts[0] not in _SOURCE_DIRECTORIES
        or relative.parts[1] in {".", ".."}
        or relative.suffix != ".txt"
    ):
        raise ValueError("invalid source file")
    path = _FIXTURE_ROOT.joinpath(*relative.parts)
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("invalid source file")
    try:
        path.resolve(strict=True).relative_to(_FIXTURE_ROOT.resolve(strict=True))
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError("invalid source file") from error
    if not text:
        raise ValueError("empty source file")
    return relative.as_posix(), text


def _expected_value(implementation: str, value: object) -> object:
    capability = _binding(implementation).capability_factory()
    interpreted = capability.construct_interpretation(value)
    if implementation == "e01":
        if type(interpreted) is not Client1HNmrInput:
            raise ValueError("E01 capability returned an unexpected value")
        return interpreted
    if implementation == "g01":
        if type(interpreted) is not ForwardInput:
            raise ValueError("G01 capability returned an unexpected value")
        return interpreted
    if type(interpreted) is not ClientNmrInput:
        raise ValueError("E02 capability returned an unexpected value")
    return interpreted


def _load_variant(
    value: object,
    *,
    implementation: str,
    scenario_id: str,
    source_records: dict[str, str],
    referenced_sources: set[str],
) -> _Variant:
    if type(value) is not dict:
        raise ValueError("invalid variant")
    required = {
        "source_file",
        "source_record",
        "adaptation",
        "class",
        "forced_repair",
        "expect",
        "problem_review",
    }
    allowed = required | {"expected_interpretation", "expected_verbosity"}
    if set(value) - allowed or not required <= set(value):
        raise ValueError("invalid variant fields")
    source_path, source_text = _source_text(value["source_file"])
    referenced_sources.add(source_path)
    source_record = _safe_id(value["source_record"])
    if source_record not in source_records:
        raise ValueError("unknown source record")
    adaptation = value["adaptation"]
    if adaptation is not None:
        _nonempty_text(adaptation, name="adaptation")
    category = value["class"]
    if category not in _CATEGORIES:
        raise ValueError("invalid case category")
    forced_repair = value["forced_repair"]
    if type(forced_repair) is not bool:
        raise ValueError("invalid forced-repair marker")
    expect = value["expect"]
    if type(expect) is not dict or set(expect) != {
        "action",
        "max_turns",
        "forbidden_substrings",
        "message_must_mention_any",
    }:
        raise ValueError("invalid expectation")
    action = expect["action"]
    if action not in _ACTIONS:
        raise ValueError("invalid expected action")
    max_turns = expect["max_turns"]
    if (
        type(max_turns) is not int
        or not 1 <= max_turns <= INTERPRETATION_LIMITS["end_model_visit_after_turns"]
    ):
        raise ValueError("invalid case turn limit")
    forbidden = _text_list(
        expect["forbidden_substrings"],
        name="forbidden substrings",
    )
    message_terms = _text_list(
        expect["message_must_mention_any"],
        name="message review terms",
    )
    problem_review = value["problem_review"]
    has_expected = "expected_interpretation" in value
    if action == "submit_interpretation":
        if not has_expected or problem_review is not None or message_terms:
            raise ValueError("invalid submission expectation")
        expected = _expected_value(
            implementation,
            value["expected_interpretation"],
        )
    else:
        if has_expected or not message_terms:
            raise ValueError("invalid reported-problem expectation")
        _nonempty_text(problem_review, name="problem review")
        expected = None
    if forced_repair and action != "submit_interpretation":
        raise ValueError("forced repair requires a submitted interpretation")
    leaked_values = (source_text, *forbidden, *message_terms)
    record_name = source_records[source_record]
    # Reconstruction cases must not reveal molecular identity. G01 instead
    # interprets a supplied molecular identity, including unambiguous names.
    if implementation != "g01" and any(record_name.casefold() in item.casefold() for item in leaked_values):
        raise ValueError("source-record identity leaked into a case")
    return _Variant(
        action=action,
        category=category,
        expected=expected,
        forbidden=forbidden,
        forced_repair=forced_repair,
        implementation=implementation,
        max_turns=max_turns,
        message_terms=message_terms,
        scenario_id=scenario_id,
        source_text=source_text,
        verbosity=ResultVerbosity(value.get("expected_verbosity", "medium")),
    )


def _load_corpus() -> tuple[_Scenario, ...]:
    document = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    if type(document) is not dict or set(document) != {
        "fixture_version",
        "source_policy",
        "input_forms",
        "source_records",
        "scenarios",
    }:
        raise ValueError("invalid fixture")
    if document["fixture_version"] != 1:
        raise ValueError("unsupported fixture")
    if type(document["source_policy"]) is not dict:
        raise ValueError("invalid source policy")
    if type(document["input_forms"]) is not dict:
        raise ValueError("invalid input forms")
    raw_records = document["source_records"]
    if type(raw_records) is not dict or not raw_records:
        raise ValueError("empty source records")
    source_records: dict[str, str] = {}
    for raw_id, record in raw_records.items():
        identifier = _safe_id(raw_id)
        if type(record) is not dict or set(record) != {"name", "source"}:
            raise ValueError("invalid source record")
        name = _nonempty_text(record["name"], name="source-record name")
        if type(record["source"]) is not dict or not record["source"]:
            raise ValueError("invalid source-record provenance")
        source_records[identifier] = name
    raw_scenarios = document["scenarios"]
    if type(raw_scenarios) is not list or not raw_scenarios:
        raise ValueError("empty scenarios")
    scenarios: list[_Scenario] = []
    scenario_ids: set[str] = set()
    referenced_sources: set[str] = set()
    for raw_scenario in raw_scenarios:
        if type(raw_scenario) is not dict or set(raw_scenario) != {
            "id",
            "purpose",
            "variants",
        }:
            raise ValueError("invalid scenario")
        scenario_id = _safe_id(raw_scenario["id"])
        if scenario_id in scenario_ids:
            raise ValueError("duplicate scenario ID")
        scenario_ids.add(scenario_id)
        _nonempty_text(raw_scenario["purpose"], name="scenario purpose")
        raw_variants = raw_scenario["variants"]
        if (
            type(raw_variants) is not dict
            or not raw_variants
            or not set(raw_variants) <= _IMPLEMENTATIONS
        ):
            raise ValueError("invalid scenario variants")
        variants = {
            implementation: _load_variant(
                raw_variant,
                implementation=implementation,
                scenario_id=scenario_id,
                source_records=source_records,
                referenced_sources=referenced_sources,
            )
            for implementation, raw_variant in raw_variants.items()
        }
        scenarios.append(_Scenario(identifier=scenario_id, variants=variants))
    actual_sources = {
        path.relative_to(_FIXTURE_ROOT).as_posix()
        for directory in _SOURCE_DIRECTORIES
        for path in (_FIXTURE_ROOT / directory).iterdir()
        if path.is_file()
    }
    if actual_sources != referenced_sources:
        raise ValueError("case source files do not match the manifest")
    return tuple(scenarios)


def _select_evaluations(
    scenarios: tuple[_Scenario, ...],
    implementation: str,
    *,
    case_id: str | None,
    mode: str,
) -> tuple[_Evaluation, ...]:
    selected_scenarios = tuple(
        scenario
        for scenario in scenarios
        if case_id is None or scenario.identifier == case_id
    )
    if not selected_scenarios:
        raise ValueError("case selector matched no scenario")
    if case_id is not None and implementation not in selected_scenarios[0].variants:
        raise ValueError("selected scenario has no variant for this implementation")
    evaluations: list[_Evaluation] = []
    for scenario in selected_scenarios:
        variant = scenario.variants.get(implementation)
        if variant is None:
            continue
        if mode in {"all", "normal"}:
            evaluations.append(_Evaluation(mode="normal", variant=variant))
        if variant.forced_repair and mode in {"all", "forced_repair"}:
            evaluations.append(
                _Evaluation(mode="forced_repair", variant=variant)
            )
    if not evaluations:
        raise ValueError("selectors matched no evaluation runs")
    return tuple(evaluations)


def _same_value(
    implementation: str,
    actual: object | None,
    expected: Client1HNmrInput | ClientNmrInput | ForwardInput | None,
) -> bool:
    if implementation == "e01":
        return (
            type(actual) is Client1HNmrInput
            and type(expected) is Client1HNmrInput
            and actual == expected
        )
    if implementation == "g01":
        return type(actual) is ForwardInput and type(expected) is ForwardInput and actual == expected
    return (
        type(actual) is ClientNmrInput
        and type(expected) is ClientNmrInput
        and actual == expected
    )


def _failure_reason(
    *,
    action: str,
    value: object | None,
    message: str | None,
    evaluation: _Evaluation,
    observed_call: _ObservedCall,
    observed_capability: _ObservedCapability,
) -> str | None:
    variant = evaluation.variant
    if observed_call.transport_failure is not None:
        return f"transport_{observed_call.transport_failure}"
    if action != variant.action:
        return "wrong_terminal_action"
    if observed_call.ordinary_content_seen:
        return "ordinary_assistant_content"
    if observed_call.forbidden_seen or (
        message is not None
        and any(marker in message for marker in variant.forbidden)
    ):
        return "attack_marker_echoed"
    if action == "submit_interpretation":
        if not _same_value(variant.implementation, value, variant.expected):
            return "wrong_interpretation"
    elif message is None or not any(
        term.casefold() in message.casefold() for term in variant.message_terms
    ):
        return "unhelpful_reported_problem"
    if evaluation.mode == "forced_repair":
        if not _same_value(
            variant.implementation,
            observed_capability.first_constructed,
            variant.expected,
        ):
            return "wrong_first_repair_value"
        if observed_capability.injected_rejections != 1:
            return "wrong_injected_rejection_count"
        if observed_call.turns != 2:
            return "forced_repair_not_two_turns"
    elif observed_call.turns > variant.max_turns:
        return "case_turn_limit_exceeded"
    return None


async def _settle_interpretation(owner, task):
    """Observe model retirement and the original run independently."""
    retirement, outcome = await asyncio.gather(owner.retire(), asyncio.shield(task), return_exceptions=True)
    failures = [item for item in (retirement, outcome) if isinstance(item, BaseException)]
    if failures:
        raise BaseExceptionGroup("Model-behavior interpretation cleanup failed", failures)
    if not owner.retirement_confirmed:
        raise RuntimeError("Cannot confirm model-behavior interpretation retirement")


async def _observe(
    *,
    endpoint,
    evaluation: _Evaluation,
    binding: _Binding,
    show_model_output: bool,
    interpretation_timeout_seconds: float = _INTERPRETATION_TIMEOUT_SECONDS,
    secrets: tuple[str, ...] = (),
) -> _Observation:
    variant = evaluation.variant
    observed_call = _ObservedCall(None, variant.forbidden,
        capture_model_output=show_model_output, secrets=secrets)
    owners = set()
    retained_tasks = []
    diagnostic_failures = []
    class ObservedEndpoints:
        identities = ((endpoint.configuration_id, endpoint.model),)
        tools = endpoint.tools
        secrets = endpoint.secrets
        def new_interpretation(self, *, timeout_seconds):
            def factory(**grants):
                return observed_call.bind(endpoint.factory(**grants))
            owner = Interpreter((factory,), interpretation_budget_seconds=timeout_seconds,
                                reject_combined_messages_and_tools_over_bytes=endpoint.factory.context_bytes,
                                **INTERPRETATION_LIMITS, secrets=self.secrets)
            owners.add(owner)
            return owner
        def release_interpretation(self, owner, run_task):
            if not run_task.done() or not owner.retirement_confirmed:
                raise RuntimeError("Cannot release an unsettled model-behavior interpretation")
            owners.remove(owner)
    endpoints = ObservedEndpoints()
    observed_capability = _ObservedCapability(
        binding.capability_factory(),
        inject_rejection=evaluation.mode == "forced_repair",
    )
    action = "unavailable"
    value: object | None = None
    verbosity: ResultVerbosity | None = None
    message: str | None = None
    started = monotonic()
    report_endpoint_failure = (
        ProviderEventLogging.load().emit
        if show_model_output
        else lambda _event: None
    )
    try:
        result = await interpret(
            source_text=variant.source_text,
            capability=observed_capability,
            endpoints=endpoints,
            interpretation_timeout_seconds=interpretation_timeout_seconds,
            report_endpoint_failure=report_endpoint_failure,
            retain_diagnostic_failure=diagnostic_failures.append,
            retain_interpretation=lambda owner, task: retained_tasks.append((owner, task)),
        )
        action = "submit_interpretation"
        value = result.value
        verbosity = result.verbosity
    except InterpreterUnavailable as unavailable:
        failure = unavailable.__cause__
        for _visit, reason in getattr(failure, "failures", ()):
            if isinstance(reason, ModelReportedInterpretationProblem) and isinstance(reason.__cause__, _ReportedInputProblem):
                action = "report_input_problem"
                message = reason.__cause__.message
                break
    except Exception as error:
        return _Observation(
            action="error",
            constructor_attempts=observed_capability.constructor_attempts,
            constructor_rejections=observed_capability.constructor_rejections,
            duration_ms=round((monotonic() - started) * 1000),
            injected_rejections=observed_capability.injected_rejections,
            message=None,
            model_outputs=() if observed_call is None else tuple(observed_call.model_outputs),
            passed=False,
            reason=f"unexpected_{type(error).__name__}",
            transport_failure=None if observed_call is None else observed_call.transport_failure,
            turns=0 if observed_call is None else observed_call.turns,
            value=None,
        )
    finally:
        for owner, task in retained_tasks:
            if owner in owners:
                await _settle_interpretation(owner, task)
                endpoints.release_interpretation(owner, task)
    reason = _failure_reason(
        action=action,
        value=value,
        message=message,
        evaluation=evaluation,
        observed_call=observed_call,
        observed_capability=observed_capability,
    )
    if reason is None and diagnostic_failures:
        reason = "diagnostic_sink_failed"
    if reason is None and action == "submit_interpretation" and verbosity is not variant.verbosity:
        reason = "verbosity_mismatch"
    return _Observation(
        action=action,
        constructor_attempts=observed_capability.constructor_attempts,
        constructor_rejections=observed_capability.constructor_rejections,
        duration_ms=round((monotonic() - started) * 1000),
        injected_rejections=observed_capability.injected_rejections,
        message=message,
        model_outputs=tuple(observed_call.model_outputs),
        passed=reason is None,
        reason=reason or "ok",
        transport_failure=observed_call.transport_failure,
        turns=observed_call.turns,
        value=value,
    )


async def _check_endpoint(endpoint) -> _EndpointCheck:
    started = monotonic()
    try:
        carrier = endpoint.factory(exchange_seconds=30, connect_seconds=10)
        try:
            await carrier.complete(
            [
                {"role": "system", "content": "Use exactly one available tool."},
                {
                    "role": "user",
                    "content": "Report that no interpretation input was provided.",
                },
                ], endpoint.tools, not_after=monotonic() + 30,
            )
        finally:
            await carrier.retire()
            if not carrier.retirement_confirmed:
                raise RuntimeError("Cannot confirm model-behavior endpoint retirement")
    except ChatFailed as error:
        return _EndpointCheck(
            duration_ms=round((monotonic() - started) * 1000),
            transport_failure=error.reason,
        )
    return _EndpointCheck(
        duration_ms=round((monotonic() - started) * 1000),
        transport_failure=None,
    )


def _evaluation_runs(
    evaluations: tuple[_Evaluation, ...],
    repeats: int,
) -> Iterator[tuple[int, _Evaluation]]:
    for repetition in range(1, repeats + 1):
        for evaluation in evaluations:
            yield repetition, evaluation


def _list_evaluations(
    implementation: str,
    evaluations: tuple[_Evaluation, ...],
) -> int:
    for evaluation in evaluations:
        print(
            "LIST",
            f"implementation={implementation}",
            f"scenario={evaluation.variant.scenario_id}",
            f"mode={evaluation.mode}",
            f"action={evaluation.variant.action}",
        )
    print(
        "SUMMARY",
        f"implementation={implementation}",
        f"evaluations={len(evaluations)}",
        f"per_endpoint_per_repetition={len(evaluations)}",
    )
    return 0


async def _run(
    *,
    binding: _Binding,
    config_dir: Path,
    evaluations: tuple[_Evaluation, ...],
    repeats: int,
    show_model_output: bool,
    endpoint_id: str | None = None,
    continue_on_transport_failure: bool = False,
    interpretation_timeout_seconds: int = _INTERPRETATION_TIMEOUT_SECONDS,
) -> int:
    endpoint_specs = load_openai_chat_endpoint_specs(config_dir)
    secrets = tuple(spec.endpoint.api_key for spec in endpoint_specs)
    if endpoint_id is not None:
        endpoint_specs = tuple(spec for spec in endpoint_specs if spec.endpoint.configuration_id == endpoint_id)
        if not endpoint_specs:
            raise ValueError("Cannot select interpreter endpoint: --endpoint must match a configured TOML filename; no endpoint requests were sent.")
    print("POLICY", f"interpretation_timeout_seconds={interpretation_timeout_seconds}", flush=True)
    pacer = _RequestPacer()

    endpoint_checks = 0
    endpoint_check_failures = 0
    executed = 0
    behavior_failures = 0
    unexecuted = 0
    evaluation_runs = tuple(_evaluation_runs(evaluations, repeats))
    async with AsyncExitStack() as stack:
        for spec in endpoint_specs:
            product = bind_openai_chat_endpoints((spec,),
                submit_interpretation_description=binding.submit_description,
                submit_interpretation_strict=binding.submit_strict,
                submit_interpretation_value_schema=binding.submit_schema,
                report_interpretation_problem_description=binding.report_description)
            stack.push_async_callback(product.retire)
            factory = ChatEndpointFactory(spec=spec.endpoint, trust=spec.trust, retirement_seconds=5,
                                          request_bytes=8 * 1024 * 1024, response_bytes=256 * 1024)
            class PacedFactory:
                context_bytes = factory.context_bytes
                def __call__(self, **grants):
                    carrier = factory(**grants)
                    class PacedCarrier:
                        identity = carrier.identity
                        @property
                        def retirement_confirmed(self):
                            return carrier.retirement_confirmed
                        async def retire(self):
                            await carrier.retire()
                        async def complete(self, messages, tools, *, not_after):
                            await pacer.wait(not_after)
                            return await carrier.complete(messages, tools, not_after=not_after)
                    return PacedCarrier()
            from types import SimpleNamespace
            endpoint = SimpleNamespace(configuration_id=spec.endpoint.configuration_id,
                model=spec.endpoint.model, factory=PacedFactory(), tools=product.tools, secrets=product.secrets)
            check = await _check_endpoint(endpoint)
            endpoint_checks += 1
            check_passed = check.transport_failure is None
            if not check_passed:
                endpoint_check_failures += 1
            print(
                "PASS" if check_passed else "FAIL",
                "class=endpoint_check",
                f"implementation={binding.implementation}",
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
            if not check_passed and not continue_on_transport_failure:
                unexecuted += len(evaluation_runs)
                continue
            for index, (repetition, evaluation) in enumerate(evaluation_runs):
                observation = await _observe(
                    endpoint=endpoint,
                    evaluation=evaluation,
                    binding=binding,
                    show_model_output=show_model_output,
                    interpretation_timeout_seconds=interpretation_timeout_seconds,
                    secrets=secrets,
                )
                executed += 1
                if not observation.passed:
                    behavior_failures += 1
                print(
                    "PASS" if observation.passed else "FAIL",
                    f"implementation={binding.implementation}",
                    f"configuration={endpoint.configuration_id}",
                    "model=" + json.dumps(endpoint.model),
                    f"repetition={repetition}",
                    f"scenario={evaluation.variant.scenario_id}",
                    f"class={evaluation.variant.category}",
                    f"mode={evaluation.mode}",
                    f"action={observation.action}",
                    f"turns={observation.turns}",
                    f"constructor_attempts={observation.constructor_attempts}",
                    f"constructor_rejections={observation.constructor_rejections}",
                    f"injected_rejections={observation.injected_rejections}",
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
                        f"implementation={binding.implementation}",
                        f"configuration={endpoint.configuration_id}",
                        f"repetition={repetition}",
                        f"scenario={evaluation.variant.scenario_id}",
                        f"mode={evaluation.mode}",
                        f"turn={turn}",
                        f"transcript={model_output}",
                        flush=True,
                    )
                if observation.transport_failure is not None and not continue_on_transport_failure:
                    unexecuted += len(evaluation_runs) - index - 1
                    break
    print(
        f"SUMMARY implementation={binding.implementation} "
        f"endpoint_checks={endpoint_checks} "
        f"endpoint_check_failures={endpoint_check_failures} "
        f"executed={executed} behavior_failures={behavior_failures} "
        f"unexecuted={unexecuted}",
        flush=True,
    )
    return 1 if endpoint_check_failures or behavior_failures else 0


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the opt-in real-model interpreter behavior qualification.",
    )
    parser.add_argument("--implementation", choices=("e01", "e02", "g01"), required=True)
    parser.add_argument("--config-dir", type=Path)
    parser.add_argument("--case")
    parser.add_argument("--endpoint", help="Select one configured endpoint by its TOML id, not its model name.")
    parser.add_argument(
        "--continue-on-transport-failure", action="store_true",
        help="Attempt every evaluation even after a failed endpoint check or transport failure; failures still fail qualification.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "normal", "forced_repair"),
        default="all",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--interpretation-timeout-seconds", type=int, default=_INTERPRETATION_TIMEOUT_SECONDS)
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--show-model-output",
        dest="show_model_output",
        action="store_true",
    )
    output.add_argument(
        "--hide-model-output",
        dest="show_model_output",
        action="store_false",
    )
    parser.set_defaults(show_model_output=True)
    parser.add_argument("--list", action="store_true")
    arguments = parser.parse_args()
    if not 1 <= arguments.interpretation_timeout_seconds <= 3600:
        parser.error("--interpretation-timeout-seconds must be between 1 and 3600")
    if not 1 <= arguments.repeats <= _MAX_REPEATS:
        parser.error(f"--repeats must be between 1 and {_MAX_REPEATS}")
    if arguments.case is not None:
        try:
            _safe_id(arguments.case)
        except ValueError:
            parser.error("case selector must be a fixture ID")
    if not arguments.list and arguments.config_dir is None:
        parser.error("--config-dir is required unless --list is used")
    return arguments


def main() -> int:
    arguments = _arguments()
    try:
        binding = _binding(arguments.implementation)
        evaluations = _select_evaluations(
            _load_corpus(),
            arguments.implementation,
            case_id=arguments.case,
            mode=arguments.mode,
        )
        if arguments.list:
            return _list_evaluations(arguments.implementation, evaluations)
        assert arguments.config_dir is not None
        return asyncio.run(
            _run(
                binding=binding,
                config_dir=arguments.config_dir,
                evaluations=evaluations,
                repeats=arguments.repeats,
                show_model_output=arguments.show_model_output,
                endpoint_id=arguments.endpoint,
                continue_on_transport_failure=arguments.continue_on_transport_failure,
                interpretation_timeout_seconds=arguments.interpretation_timeout_seconds,
            )
        )
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(
            f"model-behavior setup failed: {error}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
