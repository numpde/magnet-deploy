"""Own E01 input admission and result projection around semantic ports.

This module supplies the E01 prompt and typed constructor, then maps generic
interpreter and generation outcomes into classified analysis outcomes. Job/Attempt
mutations, operational retry pacing, and terminal publication remain generic.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)

from magnet_provider.analysis_contract import (
    AnalysisIndeterminate,
    AnalysisUnavailable,
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    ClassifiedAnalysisFailure,
)
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    E01FailureKind,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GeneratedCandidate,
    E01GenerationBackend,
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationSucceeded,
    E01GenerationRejected,
    E01GenerationUnavailable,
    E01ModelInputRejected,
    require_e01_generation_backend,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_01_jvae_nmrexp.provider_input import (
    ProviderInputError,
    admit_provider_input,
)
from magnet_provider.interpreter import (
    InterpretationCandidateRejected,
    InterpretationRejected,
    InterpretationResult,
    InterpreterEndpoint,
    InterpreterProtocolError,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    ReportedInputProblem,
    interpret,
)


RESULT_SCHEMA_ID = "magnet.e01.generation_observation.v2"
# No smaller E01 product ceiling has been approved. This seam can narrow when
# product acceptance policy is decided; until then it admits the API field cap.
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Use only when the source reliably supports the molecular formula, solvent, "
    "spectrometer frequency, and at least one proton-NMR peak, with reported "
    "chemical shift and integral for every peak. Never complete a required "
    "field by guessing."
)
REPORT_INPUT_PROBLEM_DESCRIPTION = (
    "Use when the molecular formula, solvent, spectrometer frequency, or "
    "proton-NMR peak list is absent, ambiguous, contradictory, unsupported, or "
    "incomplete. Explain what the caller must provide or clarify."
)
SUBMIT_INTERPRETATION_VALUE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "atom_counts": {
            "type": "object",
            "minProperties": 1,
            "additionalProperties": {"type": "integer", "minimum": 1},
        },
        "nmr": {
            "type": "object",
            "properties": {
                "solvent": {
                    "type": ["string", "null"],
                    "description": (
                        "Solvent stated in the source. If it is absent or "
                        "uncertain, never choose a fallback. Null is only a "
                        "repairable missing-value marker, not final model input. "
                        "Use mixed only when the source reports mixed solvents."
                    ),
                    "enum": [
                        None,
                        "CDCl3",
                        "D2O",
                        "DMSO-d6",
                        "C6D6",
                        "CD3COCD3",
                        "CD3CN",
                        "PhMe-d8",
                        "CD2Cl2",
                        "CD3OD",
                        "THF-d8",
                        "CF3CO2D",
                        "mixed",
                        "C2D2Cl4",
                        "DMF-d7",
                        "pyridine-d5",
                        "CD3CO2D",
                    ],
                },
                "mhz": {
                    "type": ["number", "null"],
                    "exclusiveMinimum": 0,
                    "description": (
                        "Positive spectrometer frequency stated in the source. If "
                        "it is absent or uncertain, never infer it. Null is only a "
                        "repairable missing-value marker, not final model input."
                    ),
                },
                "peaks": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "shift_lo": {"type": "number"},
                            "shift_hi": {"type": "number"},
                            "integral": {"type": "number"},
                            "j_vals": {
                                "type": "array",
                                "items": {"type": "number"},
                            },
                            "multiplicity": {
                                "type": ["string", "null"]
                            },
                        },
                        "required": [
                            "shift_lo",
                            "shift_hi",
                            "integral",
                            "j_vals",
                            "multiplicity",
                        ],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["solvent", "mhz", "peaks"],
            "additionalProperties": False,
        },
    },
    "required": ["atom_counts", "nmr"],
    "additionalProperties": False,
}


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


class E01InterpretationCapability:
    """Own the per-interpretation E01 prompt and typed constructor."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> _E01InterpretedInput:
        """Construct typed input while keeping malformed tool output repairable."""

        try:
            interpretation = Client1HNmrInput.from_json_dict(value)
        except ClientInputError as error:
            # Repair consumes this same diagnostic text. Retaining the client
            # error as a cause would only repeat it in local tracebacks.
            raise InterpreterProtocolError(str(error)) from None
        if interpretation.smiles is not None:
            # The shared typed facade admits a SMILES branch, but this selected
            # capability does not. Rejecting it here lets the interpreter repair
            # its own tool output instead of turning an assistant protocol
            # violation into a caller rejection.
            raise InterpreterProtocolError(
                "This interpretation accepts molecular formula and proton-NMR "
                "input only, but "
                f"smiles = {interpretation.smiles!r} "
                f"(type={type(interpretation.smiles).__name__})"
            )
        if interpretation.solvent == "not_known":
            # The checkpoint vocabulary has an unknown-solvent category, but
            # this source interpreter requires reported solvent evidence.
            raise InterpreterProtocolError(
                "This interpretation requires a source-reported solvent, but "
                f"solvent = {interpretation.solvent!r} "
                f"(type={type(interpretation.solvent).__name__}) is the "
                "model-internal missing-solvent category"
            )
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
        generation_backend: E01GenerationBackend,
    ) -> None:
        if type(interpreter_endpoints) is not tuple or not interpreter_endpoints:
            raise TypeError("interpreter_endpoints must be a non-empty tuple")
        self._capability = E01InterpretationCapability()
        self._interpreter_endpoints = interpreter_endpoints
        self._interpretation_timeout_seconds = interpretation_timeout_seconds
        self._generation_backend = require_e01_generation_backend(
            generation_backend
        )

    @property
    def analysis_kind_ref(self) -> str:
        return ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        try:
            await self._generation_backend.ensure_ready()
        except E01GenerationUnavailable:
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
                report_endpoint_failure=event_logging.emit,
                admit_interpretation=self._admit_model_input,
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
        except InterpretationRejected as rejection:
            _report_interpreter_route(
                event_logging=event_logging,
                provider_attempt_key=request.provider_attempt_key,
                disposition="model_input_rejected",
                configuration_id=rejection.configuration_id,
                attempted_configuration_ids=rejection.attempted_configuration_ids,
            )
            return ClassifiedAnalysisFailure(
                E01FailureKind.MODEL_INPUT_REJECTED.value,
                rejection.diagnostic,
            )
        except E01GenerationUnavailable:
            return AnalysisUnavailable("runner_validation_unavailable")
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
            generation = await self._generation_backend.generate(
                client_input=interpreted.model_input,
                generation_intent=interpreted.generation_intent,
                provider_attempt_key=request.provider_attempt_key,
            )
        except E01GenerationIndeterminate:
            return AnalysisIndeterminate()

        match generation:
            case E01ModelInputRejected():
                return AnalysisUnavailable("runner_admission_changed")
            case E01GenerationRejected(diagnostic=diagnostic):
                return ClassifiedAnalysisFailure(
                    E01FailureKind.RUNNER_REQUEST_REJECTED.value,
                    diagnostic,
                )
            case E01GenerationFailed(diagnostic=diagnostic):
                return ClassifiedAnalysisFailure(
                    E01FailureKind.RUNNER_EXECUTION_FAILED.value,
                    diagnostic,
                )
            case E01GenerationSucceeded():
                return _generation_result(
                    provider_attempt_key=request.provider_attempt_key,
                    interpretation=interpretation,
                    generation=generation,
                )
            case _:
                raise RuntimeError("unexpected generation result")

    async def _admit_model_input(self, interpreted: _E01InterpretedInput) -> None:
        admission = await self._generation_backend.validate_model_input(
            client_input=interpreted.model_input,
        )
        match admission:
            case None:
                return
            case E01ModelInputRejected(diagnostic=diagnostic):
                raise InterpretationCandidateRejected(diagnostic)
            case _:
                raise RuntimeError("unexpected model-input validation result")


def _generation_result(
    *,
    provider_attempt_key: str,
    interpretation: InterpretationResult[_E01InterpretedInput],
    generation: E01GenerationSucceeded,
) -> AnalysisSucceeded:
    """Project semantic generation and interpreter provenance as E01 JSON."""

    document: dict[str, JsonValue] = {
        "branch": "nmr",
        "candidates": [
            _result_candidate(index, candidate)
            for index, candidate in enumerate(generation.candidates)
        ],
        "decode": generation.decode,
        "interpretation": {
            "attempted_configuration_ids": list(
                interpretation.attempted_configuration_ids
            ),
            "configuration_id": interpretation.configuration_id,
            "model": interpretation.model,
        },
        "model_input": generation.model_input,
        "provider_attempt_key": provider_attempt_key,
        "schema_id": RESULT_SCHEMA_ID,
        "seed": generation.seed,
    }
    return AnalysisSucceeded(RESULT_SCHEMA_ID, canonical_json_bytes(document))


def _result_candidate(
    index: int,
    candidate: E01GeneratedCandidate,
    /,
) -> dict[str, JsonValue]:
    projected: dict[str, JsonValue] = {
        "index": index,
        "text": candidate.text,
    }
    if candidate.token_ids is not None:
        projected["token_ids"] = list(candidate.token_ids)
    if candidate.tokens is not None:
        projected["tokens"] = list(candidate.tokens)
    return projected


def _report_interpreter_route(
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    disposition: str,
    configuration_id: str | None,
    attempted_configuration_ids: tuple[str, ...],
) -> None:
    """Render bounded route IDs in Docker logs; model content stays private."""

    event_logging.emit(
        _events.InterpreterRoute(
            provider_attempt_key=provider_attempt_key,
            disposition=disposition,
            configuration_id=configuration_id,
            attempted_configuration_ids=attempted_configuration_ids,
        )
    )
