"""Own E01 input admission and result projection around generic runtime ports.

This module supplies the E01 prompt and typed constructor, then maps generic
interpreter and runner outcomes into classified analysis outcomes. Job/Attempt
mutations, operational retry pacing, and terminal publication remain generic.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)

from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.controller import (
    AnalysisIndeterminate,
    AnalysisUnavailable,
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    ClassifiedAnalysisFailure,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    E01FailureKind,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_01_jvae_nmrexp.provider_input import (
    ProviderInputError,
    admit_provider_input,
)
from magnet_provider.interpreter import (
    InterpretationResult,
    InterpreterEndpoint,
    InterpreterProtocolError,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    ReportedInputProblem,
    interpret,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)


RESULT_SCHEMA_ID = "magnet.e01.generation_observation.v1"
# No smaller E01 product ceiling has been approved. This seam can narrow when
# product acceptance policy is decided; until then it admits the API field cap.
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"


@dataclass(frozen=True, slots=True)
class _E01InterpretedInput:
    """Keep scientific input distinct from intent in one interpreter result."""

    model_input: Client1HNmrInput
    generation_intent: GenerationIntent


def _analysis_unavailability_kind(
    unavailable: InterpreterUnavailable,
) -> str:
    match unavailable.reason:
        case InterpreterUnavailableReason.PROMPT_UNAVAILABLE:
            return "interpreter_prompt_unavailable"
        case InterpreterUnavailableReason.DEADLINE_EXCEEDED:
            return "interpreter_deadline_exceeded"
        case InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED:
            return "interpreter_endpoints_exhausted"
    raise AssertionError("interpreter unavailable reason was not closed")


class E01Generator(Protocol):
    """Perform one E01 generation from the authoritative interpreted value.

    Readiness returns only after a loaded boot is attached and uses
    ``TimeoutError`` solely for bounded boot absence. A successful generation
    is the exact correlated response already validated by the concrete E01
    runner; protocol drift is raised, never returned.
    """

    async def ensure_ready(self) -> None: ...

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]: ...


class E01InterpretationCapability:
    """Own the per-interpretation E01 prompt and typed constructor."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> _E01InterpretedInput:
        try:
            interpretation = Client1HNmrInput.from_json_dict(value)
        except ClientInputError:
            # The authoritative JSON boundary normalizes its documented shape
            # and value rejections without exposing input-bearing diagnostics.
            raise InterpreterProtocolError(
                "submitted_value_not_constructible"
            ) from None
        if interpretation.smiles is not None:
            # The shared typed facade admits a SMILES branch, but this selected
            # capability does not. Rejecting it here lets the interpreter repair
            # its own tool output instead of turning an assistant protocol
            # violation into a caller rejection.
            raise InterpreterProtocolError(
                "submitted_value_outside_capability"
            ) from None
        return _E01InterpretedInput(
            model_input=interpretation,
            # The current interpreter contract extracts scientific input only.
            # This explicit empty value keeps that absence separate from E01's
            # fixed decoder policy until client generation choices are defined.
            generation_intent=GenerationIntent(),
        )


class E01AnalysisProcessor:
    """Apply E01 admission to verified freeform input, then produce an outcome.

    The processor reports generic progress but never performs provider-API
    mutations. ``AnalysisUnavailable`` means interpretation produced no
    trustworthy answer before runner execution and therefore authorizes
    same-request reinvocation.
    """

    def __init__(
        self,
        *,
        interpreter_endpoints: tuple[InterpreterEndpoint, ...],
        interpretation_timeout_seconds: float,
        generator: E01Generator,
    ) -> None:
        if type(interpreter_endpoints) is not tuple or not interpreter_endpoints:
            raise TypeError("interpreter_endpoints must be a non-empty tuple")
        if not callable(getattr(generator, "ensure_ready", None)):
            raise TypeError("generator.ensure_ready must be callable")
        if not callable(getattr(generator, "generate", None)):
            raise TypeError("generator.generate must be callable")
        self._capability = E01InterpretationCapability()
        self._interpreter_endpoints = interpreter_endpoints
        self._interpretation_timeout_seconds = interpretation_timeout_seconds
        self._generator = generator

    @property
    def analysis_kind_ref(self) -> str:
        return ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        try:
            await self._generator.ensure_ready()
        except TimeoutError:
            # A bounded absence of a loaded boot is retryable before Server A
            # admits the attempt. Every other attachment failure is drift or a
            # broken local invariant and must remain fatal to the controller.
            return False
        return True

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        """Interpret and execute E01 input while reporting generic phases.

        ``preparing`` covers provider-input validation and interpretation.
        ``running`` means runner invocation is imminent; it does not claim that
        model or GPU execution has begun.
        """

        if type(request) is not AnalysisRequest:
            raise TypeError("request must be an AnalysisRequest")
        # Interpretation fallback and its final route belong to one analysis
        # attempt, so both reuse the policy snapshot taken at this boundary.
        event_logging = ProviderEventLogging.load()
        await progress.report(AttemptProgressPhase.PREPARING)
        try:
            source_text = admit_provider_input(
                request.job_input.specification_text
            )
        except ProviderInputError:
            return ClassifiedAnalysisFailure(
                E01FailureKind.PROVIDER_INPUT_REJECTED.value,
            )

        try:
            interpretation = await interpret(
                source_text=source_text,
                capability=self._capability,
                endpoints=self._interpreter_endpoints,
                interpretation_timeout_seconds=(
                    self._interpretation_timeout_seconds
                ),
                report_endpoint_failure=(
                    event_logging.interpreter_endpoint_failure
                ),
            )
        except ReportedInputProblem as problem:
            _report_interpreter_route(
                event_logging=event_logging,
                provider_attempt_key=request.provider_attempt_key,
                disposition="reported_input_problem",
                configuration_id=problem.configuration_id,
                attempted_configuration_ids=problem.attempted_configuration_ids,
            )
            return ClassifiedAnalysisFailure(
                E01FailureKind.REPORTED_INPUT_PROBLEM.value,
                problem.message,
            )
        except InterpreterUnavailable as unavailable:
            _report_interpreter_route(
                event_logging=event_logging,
                provider_attempt_key=request.provider_attempt_key,
                disposition="unavailable",
                configuration_id=None,
                attempted_configuration_ids=(
                    unavailable.attempted_configuration_ids
                ),
            )
            return AnalysisUnavailable(
                _analysis_unavailability_kind(unavailable)
            )
        _report_interpreter_route(
            event_logging=event_logging,
            provider_attempt_key=request.provider_attempt_key,
            disposition="submitted_interpretation",
            configuration_id=interpretation.configuration_id,
            attempted_configuration_ids=(
                interpretation.attempted_configuration_ids
            ),
        )
        interpreted = interpretation.value
        await progress.report(AttemptProgressPhase.RUNNING)
        try:
            outcome, response = await self._generator.generate(
                client_input=interpreted.model_input,
                generation_intent=interpreted.generation_intent,
                provider_attempt_key=request.provider_attempt_key,
            )
        except RunnerRequestIndeterminate:
            return AnalysisIndeterminate()

        if outcome is not RunnerTerminalOutcome.SUCCEEDED:
            # Failure envelopes contain only their schema and the already
            # matched request ID. The outcome is their complete meaning.
            del response

        match outcome:
            case RunnerTerminalOutcome.REQUEST_REJECTED:
                return ClassifiedAnalysisFailure(
                    E01FailureKind.RUNNER_REQUEST_REJECTED.value,
                )
            case RunnerTerminalOutcome.EXECUTION_FAILED:
                return ClassifiedAnalysisFailure(
                    E01FailureKind.RUNNER_EXECUTION_FAILED.value,
                )
            case RunnerTerminalOutcome.SUCCEEDED:
                return _generation_result(
                    provider_attempt_key=request.provider_attempt_key,
                    interpretation=interpretation,
                    response=response,
                )
            case _:
                raise RuntimeError("unexpected E01 generation outcome")


def _generation_result(
    *,
    provider_attempt_key: str,
    interpretation: InterpretationResult[_E01InterpretedInput],
    response: dict[str, JsonValue],
) -> AnalysisSucceeded:
    """Project validated runner evidence and interpreter provenance as E01 JSON."""

    candidates = cast(list[JsonValue], response["candidates"])
    document: dict[str, JsonValue] = {
        "branch": response["branch"],
        "candidates": [
            {"index": index} | cast(dict[str, JsonValue], candidate)
            for index, candidate in enumerate(candidates)
        ],
        "decode": response["decode"],
        "interpretation": {
            "attempted_configuration_ids": list(
                interpretation.attempted_configuration_ids
            ),
            "configuration_id": interpretation.configuration_id,
            "model": interpretation.model,
        },
        "model_input": response["model_input"],
        "provider_attempt_key": provider_attempt_key,
        "schema_id": RESULT_SCHEMA_ID,
        "seed": response["seed"],
    }
    return AnalysisSucceeded(RESULT_SCHEMA_ID, canonical_json_bytes(document))


def _report_interpreter_route(
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    disposition: str,
    configuration_id: str | None,
    attempted_configuration_ids: tuple[str, ...],
) -> None:
    """Render bounded route IDs in Docker logs; model content stays private."""

    interpreter_event = "route"
    event_logging.interpreter_route(
        f"{interpreter_event=}; {provider_attempt_key=}; {disposition=}; "
        f"{configuration_id=}; {attempted_configuration_ids=}"
    )
