"""Own interpretation, model execution, and result projection.

The processor converts verified freeform Job text into the exact model input,
requires both spectra promised by the analysis kind, invokes one
generation backend, and projects the resulting execution evidence. Generic
Attempt mutation and retry policy remain outside this binding.
"""

from __future__ import annotations

from pathlib import Path

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientInputError,
    ClientNmrInput,
)

from magnet_provider.analysis_contract import (
    AnalysisIndeterminate,
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ClassifiedAnalysisFailure,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
)
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.interpreter import (
    InterpretationResult,
    InterpretationCandidateRejected,
    InterpretationRejected,
    InterpreterEndpoint,
    InterpreterProtocolError,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    ReportedInputProblem,
    interpret,
)
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_02_ch_nmrexp.analysis_failure_policy import (
    FailureKind,
)
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GeneratedCandidate,
    GenerationBackend,
    GenerationExecutionFailed,
    GenerationInputRejected,
    GenerationIndeterminate,
    GenerationSucceeded,
    GenerationRequestRejected,
    GenerationUnavailable,
    require_generation_backend,
)
from magnet_provider_bindings.e_02_ch_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_02_ch_nmrexp.provider_input import (
    SourceTextError,
    admit_source_text,
)


RESULT_SCHEMA_ID = "magnet.e02.generation_observation.v1"
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES
REQUIRED_NUCLEI = ("1H", "13C")
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Use when the molecular formula and both required spectra are available, "
    "with at least one peak in each spectrum. Represent absent nullable fields "
    "within spectra and peaks with the schema's null."
)
REPORT_INPUT_PROBLEM_DESCRIPTION = (
    "Use when the molecular formula, either required spectrum, or either "
    "spectrum's required nonempty peak list is absent, ambiguous, "
    "contradictory, or unsupported. Also use when a reported spectrum or peak "
    "value cannot be represented by the schema. Nullable facts alone are not "
    "an input problem. Explain what the caller must provide or clarify."
)
_NULLABLE_NUMBER_SCHEMA = {"type": ["number", "null"]}
_NULLABLE_NONZERO_NUMBER_SCHEMA = {
    "anyOf": [
        {"type": "number", "exclusiveMaximum": 0},
        {"type": "number", "exclusiveMinimum": 0},
        {"type": "null"},
    ]
}
_SPECTRUM_SCHEMA = {
    "type": "object",
    "properties": {
        "solvent": {
            "type": ["string", "null"],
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
        "mhz": _NULLABLE_NUMBER_SCHEMA,
        "peaks": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "shift_lo": _NULLABLE_NUMBER_SCHEMA,
                    "shift_hi": _NULLABLE_NUMBER_SCHEMA,
                    "integral": _NULLABLE_NUMBER_SCHEMA,
                    "j_vals": {
                        "type": "array",
                        "items": _NULLABLE_NONZERO_NUMBER_SCHEMA,
                    },
                    "multiplicity": {"type": ["string", "null"]},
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
}
SUBMIT_INTERPRETATION_VALUE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "atom_inventory": {
            "type": "array",
            "description": (
                "Formula identities and counts, excluding ordinary neutral "
                "unlabelled hydrogen (atomic_number=1, isotope=0, formal_charge=0), "
                "which this model represents implicitly. Preserve labelled or "
                "charged hydrogen."
            ),
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "atomic_number": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 118,
                    },
                    "isotope": {"type": "integer", "minimum": 0},
                    "formal_charge": {"type": "integer"},
                    "count": {"type": "integer", "minimum": 1},
                },
                "required": [
                    "atomic_number",
                    "isotope",
                    "formal_charge",
                    "count",
                ],
                "additionalProperties": False,
            },
        },
        "nmr": {
            "type": "object",
            "properties": {
                "1H": _SPECTRUM_SCHEMA,
                "13C": _SPECTRUM_SCHEMA,
            },
            "required": list(REQUIRED_NUCLEI),
            "additionalProperties": False,
        },
    },
    "required": ["atom_inventory", "nmr"],
    "additionalProperties": False,
}


def _analysis_unavailability_kind(unavailable: InterpreterUnavailable) -> str:
    match unavailable.reason:
        case InterpreterUnavailableReason.PROMPT_UNAVAILABLE:
            return "interpreter_prompt_unavailable"
        case InterpreterUnavailableReason.DEADLINE_EXCEEDED:
            return "interpreter_deadline_exceeded"
        case InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED:
            return "interpreter_endpoints_exhausted"
    raise AssertionError("interpreter unavailable reason was not closed")


class InterpretationCapability:
    """Admit only the exact combined-NMR input promised by this analysis kind."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> ClientNmrInput:
        """Construct typed input while keeping malformed tool output repairable."""

        try:
            model_input = ClientNmrInput.from_json_dict(value)
        except ClientInputError as error:
            # Repair consumes this same diagnostic text. Retaining the client
            # error as a cause would only repeat it in local tracebacks.
            raise InterpreterProtocolError(str(error)) from None
        nuclei = tuple(spectrum.nucleus for spectrum in model_input.spectra)
        # The shared facade can represent explicit hydrogen, but this selected
        # model's ordinary neutral hydrogen is implicit. Enforce the existing
        # prompt contract here instead of silently accepting a wrong inventory
        # or deleting a model-supplied value behind the interpreter's back.
        if any(atom.atomic_number == 1 and atom.isotope == 0 and atom.formal_charge == 0
               for atom in model_input.atom_inventory):
            raise InterpreterProtocolError(
                "Ordinary neutral unlabelled hydrogen is implicit in this model; "
                "omit its atom_inventory row (atomic_number=1, isotope=0, formal_charge=0). "
                "Preserve labelled or charged hydrogen and all other source-supported values."
            )
        if nuclei != REQUIRED_NUCLEI:
            missing_nuclei = tuple(
                nucleus for nucleus in REQUIRED_NUCLEI if nucleus not in nuclei
            )
            raise InterpreterProtocolError(
                "submit_interpretation is missing required NMR spectra, "
                f"but submitted nuclei = {nuclei!r}, "
                f"missing nuclei = {missing_nuclei!r}"
            )
        unknown_solvents = tuple(
            (spectrum.nucleus, spectrum.solvent)
            for spectrum in model_input.spectra
            if spectrum.solvent == "not_known"
        )
        if unknown_solvents:
            # The codec owns translation from public null to the checkpoint's
            # unknown-solvent category; the interpreter must not expose it.
            raise InterpreterProtocolError(
                "submit_interpretation requires null when a solvent is "
                "unknown, but submitted model-internal solvent values = "
                f"{unknown_solvents!r}"
            )
        return model_input


class AnalysisProcessor:
    """Interpret one immutable request and execute the selected model."""

    def __init__(
        self,
        *,
        interpreter_endpoints: tuple[InterpreterEndpoint, ...],
        interpretation_timeout_seconds: float,
        generation_backend: GenerationBackend,
    ) -> None:
        if type(interpreter_endpoints) is not tuple or not interpreter_endpoints:
            raise TypeError("interpreter_endpoints must be a non-empty tuple")
        self._capability = InterpretationCapability()
        self._interpreter_endpoints = interpreter_endpoints
        self._interpretation_timeout_seconds = interpretation_timeout_seconds
        self._generation_backend = require_generation_backend(
            generation_backend
        )

    @property
    def analysis_kind_ref(self) -> str:
        return ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        try:
            await self._generation_backend.ensure_ready()
        except GenerationUnavailable:
            return False
        return True

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        event_logging = ProviderEventLogging.load()
        await progress.report(AttemptProgressPhase.PREPARING)
        try:
            source_text = admit_source_text(
                request.job_input.specification_text
            )
        except SourceTextError as error:
            return ClassifiedAnalysisFailure(
                FailureKind.PROVIDER_INPUT_REJECTED.value,
                ProviderDiagnosticText(str(error)),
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
                provider_attempt_key=request.provider_attempt_key,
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
                FailureKind.REPORTED_INPUT_PROBLEM.value,
                problem.message,
            )
        except InterpretationRejected as rejection:
            _report_interpreter_route(
                event_logging=event_logging,
                provider_attempt_key=request.provider_attempt_key,
                disposition="model_input_rejected",
                configuration_id=rejection.configuration_id,
                attempted_configuration_ids=(
                    rejection.attempted_configuration_ids
                ),
            )
            return ClassifiedAnalysisFailure(
                FailureKind.MODEL_INPUT_REJECTED.value,
                rejection.diagnostic,
            )
        except GenerationUnavailable:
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
            attempted_configuration_ids=interpretation.attempted_configuration_ids,
        )
        await progress.report(AttemptProgressPhase.RUNNING)
        model_input = interpretation.value
        try:
            generation = await self._generation_backend.generate(
                client_input=model_input,
                provider_attempt_key=request.provider_attempt_key,
            )
        except GenerationIndeterminate:
            return AnalysisIndeterminate()

        match generation:
            case GenerationInputRejected():
                # Admission already succeeded inside the interpretation
                # deadline. A replacement runner disagreeing at generation is
                # operational drift; retrying the analysis gives the model a
                # fresh repair conversation instead of blaming caller input.
                return AnalysisUnavailable("runner_admission_changed")
            case GenerationRequestRejected(diagnostic=diagnostic):
                return ClassifiedAnalysisFailure(
                    FailureKind.RUNNER_REQUEST_REJECTED.value,
                    diagnostic,
                )
            case GenerationExecutionFailed(diagnostic=diagnostic):
                return ClassifiedAnalysisFailure(
                    FailureKind.RUNNER_EXECUTION_FAILED.value,
                    diagnostic,
                )
            case GenerationSucceeded():
                return _generation_result(
                    provider_attempt_key=request.provider_attempt_key,
                    interpretation=interpretation,
                    generation=generation,
                )
            case _:
                raise RuntimeError("unexpected generation result")

    async def _admit_model_input(self, model_input: ClientNmrInput) -> None:
        admission = await self._generation_backend.validate_model_input(
            client_input=model_input,
        )
        match admission:
            case None:
                return
            case GenerationInputRejected(diagnostic=diagnostic):
                raise InterpretationCandidateRejected(diagnostic)
            case _:
                raise RuntimeError("unexpected model-input validation result")


def _generation_result(
    *,
    provider_attempt_key: str,
    interpretation: InterpretationResult[ClientNmrInput],
    generation: GenerationSucceeded,
) -> AnalysisSucceeded:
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
    candidate: GeneratedCandidate,
    /,
) -> dict[str, JsonValue]:
    return {"index": index, "smiles": candidate.smiles}


def _report_interpreter_route(
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    disposition: str,
    configuration_id: str | None,
    attempted_configuration_ids: tuple[str, ...],
) -> None:
    event_logging.emit(
        _events.InterpreterRoute(
            provider_attempt_key=provider_attempt_key,
            disposition=disposition,
            configuration_id=configuration_id,
            attempted_configuration_ids=attempted_configuration_ids,
        )
    )
