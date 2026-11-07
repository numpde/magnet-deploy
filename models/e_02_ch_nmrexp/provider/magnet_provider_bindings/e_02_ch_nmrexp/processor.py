"""Own interpretation, model execution, and result projection.

The processor converts verified freeform Job text into the exact model input,
requires both spectra promised by the analysis kind, invokes one
generation backend, and projects the resulting execution evidence. Generic
Attempt mutation and retry policy remain outside this binding.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from hashlib import sha256
from functools import partial
import json
from pathlib import Path

from provider_core.analysis import (
    AnalysisFailure, AnalysisSession, AnalysisSuccess, ObservedWorkerCrash, PreparedAnalysis,
)
from provider_core.attempt_record import ProtectedEvidence
from provider_core.conversation import independent_interruption_failure
from provider_core.task_boundary import contain_task_exit
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.runner_session import (
    NativeWorkerExited, RunnerRequestIndeterminate, RunnerRetirementFailed,
)
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import encode_model_input

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientInputError,
    ClientNmrInput,
)

from magnet_provider.analysis_contract import (
    AnalysisContractError,
    AnalysisOutcomeUnresolved,
    RunAuthority,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ClassifiedAnalysisFailure,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.interpreter import (
    InterpretationCandidateRejected,
    InterpreterProtocolError,
    InterpreterRetirementError,
    InterpretingSession,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    interpret,
)
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_02_ch_nmrexp.analysis_failure_policy import (
    FailureKind,
)
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GenerationBackend,
    GenerationExecutionFailed,
    GenerationInputRejected,
    GenerationIndeterminate,
    GenerationSucceeded,
    GenerationTooLarge,
    GenerationRequestRejected,
    GenerationUnavailable,
    require_generation_backend,
)
from magnet_provider_bindings.e_02_ch_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_02_ch_nmrexp.provider_input import (
    SourceTextError,
    admit_source_text,
)


RESULT_SCHEMA_ID = "magnet.e02.generation_observation.v3"
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES
REQUIRED_NUCLEI = ("1H", "13C")
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Use when the molecular formula and both required spectra are available, "
    "with at least one peak in each spectrum. Represent absent nullable fields "
    "within spectra and peaks with the schema's null."
)
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Use when you cannot produce a complete source-supported interpretation. "
    "Explain if you cannot identify the formula or either required nonempty peak list, "
    "or if a source-supported value cannot be represented by the schema. "
    "Nullable facts alone do not prevent interpretation."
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
        interpreter_endpoints,
        interpretation_timeout_seconds: float,
        generation_backend: GenerationBackend,
    ) -> None:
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
        if self._interpreter_endpoints.retry_seconds > 0:
            return False
        try:
            await self._generation_backend.ensure_ready()
        except GenerationUnavailable:
            return False
        return True

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        return _E02Session(self, authority, report_availability, wait_before_retry)

    async def _interpret_request(self, request: AnalysisRequest, report_condition, *, retain_interpretation=None, retain_diagnostic_failure=None, wait_for_interpreter_retirement=None):
        event_logging = ProviderEventLogging.load()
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
                retain_interpretation=retain_interpretation,
                retain_diagnostic_failure=retain_diagnostic_failure,
                wait_for_interpreter_retirement=wait_for_interpreter_retirement,
                admit_interpretation=partial(self._admit_model_input, report_condition=report_condition),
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
            if unavailable.reason is InterpreterUnavailableReason.INPUT_CONTEXT_REJECTED:
                return ClassifiedAnalysisFailure(
                    FailureKind.INTERPRETATION_CONTEXT_REJECTED.value,
                    ProviderDiagnosticText(core_failure_diagnostic(unavailable, maximum_chars=1024)),
                )
            if unavailable.reason in (
                InterpreterUnavailableReason.DEADLINE_EXCEEDED,
                InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
            ):
                return ClassifiedAnalysisFailure(
                    FailureKind.INTERPRETATION_EXHAUSTED.value,
                    ProviderDiagnosticText(core_failure_diagnostic(unavailable, maximum_chars=1024)),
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
        return interpretation

    async def _generate_interpretation(self, request, interpretation, report_condition):
        model_input = interpretation.value
        try:
            generation = await self._generation_backend.generate(
                client_input=model_input,
                provider_attempt_key=request.provider_attempt_key,
                result_context={
                    "schema_id": RESULT_SCHEMA_ID,
                    "provider_attempt_key": request.provider_attempt_key,
                    "interpretation": {
                        "attempted_configuration_ids": list(interpretation.attempted_configuration_ids),
                        "configuration_id": interpretation.configuration_id,
                        "model": interpretation.model,
                    },
                },
                maximum_result_bytes=MAX_RESULT_BYTES,
                verbosity=interpretation.verbosity,
                report_condition=report_condition,
            )
        except GenerationIndeterminate as cause:
            raise AnalysisOutcomeUnresolved(
                "Cannot establish the E02 generation outcome; retain this Attempt without repeating its calculation."
            ) from cause

        match generation:
            case GenerationInputRejected():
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
            case GenerationTooLarge():
                return ClassifiedAnalysisFailure(FailureKind.RESULT_TOO_LARGE.value)
            case GenerationSucceeded():
                return AnalysisSucceeded(RESULT_SCHEMA_ID, generation.canonical_result)
            case _:
                raise RuntimeError("unexpected generation result")

    async def _admit_model_input(self, model_input: ClientNmrInput, *, report_condition) -> None:
        admission = await self._generation_backend.validate_model_input(
            client_input=model_input,
            report_condition=report_condition,
        )
        match admission:
            case None:
                return
            case GenerationInputRejected(diagnostic=diagnostic):
                raise InterpretationCandidateRejected(diagnostic)
            case _:
                raise RuntimeError("unexpected model-input validation result")


class _E02Session(InterpretingSession):
    """Retain one admitted interpretation and consume its generation handle once."""

    def __init__(self, processor, authority, report_availability, wait_before_retry):
        self._processor, self._authority = processor, authority
        self._report_availability, self._wait_before_retry = report_availability, wait_before_retry
        self._acknowledged = self._request = self._interpretation = self._prepared = None
        self._phase_task = self._cleanup = self._endpoint_cleanup = None
        self._interpreter_work = None
        self._interpreter_diagnostic_failure = None
        self._interruption_failure = None
        self._retired = False

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._retired or self._acknowledged is not None:
            raise RuntimeError("Cannot prepare E02 analysis: this session already accepted work or retired.")
        self._acknowledged = acknowledged
        self._request = AnalysisRequest(json.loads(acknowledged.start.body)["provider_attempt_key"], instructions)
        return await self._run_phase("preparing", self._prepare, report_condition)

    async def _prepare(self, report_condition):
        unavailable = False
        condition = None
        while True:
            interpretation = await self._processor._interpret_request(
                self._request, report_condition, retain_interpretation=self._retain_interpretation,
                retain_diagnostic_failure=self._retain_interpreter_diagnostic_failure,
                wait_for_interpreter_retirement=self._wait_for_interpreter_retirement,
            )
            if type(interpretation) is not AnalysisUnavailable:
                break
            if not unavailable:
                if not await self._report_availability(False):
                    raise AnalysisOutcomeUnresolved("Cannot continue E02 preparation: its availability owner stopped the retry campaign.")
                unavailable = True
            if condition != interpretation.kind:
                condition = interpretation.kind
                await report_condition(condition)
            if not await self._wait_before_retry():
                raise AnalysisOutcomeUnresolved("Cannot continue E02 preparation: its retry wait ended before a verified interpretation returned.")
        if unavailable:
            if not await self._report_availability(True):
                raise AnalysisOutcomeUnresolved("Cannot accept E02 preparation: its availability owner did not permit recovery.")
            await report_condition(None)
        if type(interpretation) is ClassifiedAnalysisFailure:
            return self._public_outcome(interpretation)
        self._interpretation = interpretation
        candidate = canonical_json_bytes({
            "input_fingerprint": self._request.job_input.identity.input_fingerprint,
            "model_input": encode_model_input(interpretation.value),
            "verbosity": interpretation.verbosity.value,
        })
        self._prepared = PreparedAnalysis(ProtectedEvidence(
            "magnet.e02.prepared.v1", canonical_json_bytes({"sha256": sha256(candidate).hexdigest()}),
        ))
        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if self._retired or self._prepared is None or prepared is not self._prepared:
            raise RuntimeError("Cannot execute E02 generation: its original prepared handle is absent, consumed or retired.")
        self._prepared = None
        return await self._run_phase("running", self._execute, report_condition)

    async def _execute(self, report_condition):
        outcome = await self._processor._generate_interpretation(self._request, self._interpretation, report_condition)
        if type(outcome) is AnalysisUnavailable:
            raise AnalysisOutcomeUnresolved(
                "Cannot publish E02 generation: the runner rejected an input admitted during preparation. "
                "Retain this Attempt without repeating its calculation."
            )
        return self._public_outcome(outcome)

    def _public_outcome(self, outcome):
        facts = {"input_fingerprint": self._request.job_input.identity.input_fingerprint}
        if type(outcome) is ClassifiedAnalysisFailure and outcome.kind == FailureKind.INTERPRETATION_EXHAUSTED.value:
            facts["interpreter_failure"] = outcome.reported_message
        evidence = ProtectedEvidence("magnet.e02.outcome.v1", canonical_json_bytes(facts))
        if type(outcome) is AnalysisSucceeded:
            if (outcome.result_schema_id != self._authority.result_schema_id
                    or len(outcome.canonical_result) > self._authority.maximum_result_bytes):
                raise AnalysisOutcomeUnresolved("Cannot publish E02 generation: it exceeds the schema or byte allowance selected for this Attempt.")
            return AnalysisSuccess(outcome.result_schema_id, outcome.canonical_result, evidence)
        if type(outcome) is not ClassifiedAnalysisFailure:
            raise AnalysisOutcomeUnresolved("Cannot publish E02 analysis: no verified result or reviewed failure was returned.")
        try:
            resolved = self._authority.failure_policy.resolve(outcome)
        except AnalysisContractError as cause:
            raise AnalysisOutcomeUnresolved("Cannot publish E02 analysis failure: its classification has no matching reviewed publication rule.") from cause
        if resolved is None:
            raise AnalysisOutcomeUnresolved("Cannot publish E02 analysis failure: its reviewed policy requires retaining the Attempt.")
        return AnalysisFailure(resolved.failure_code, resolved.failure_message, evidence)

    async def _run_phase(self, phase, operation, *args):
        task = asyncio.create_task(contain_task_exit(operation, *args))
        self._phase_task = task
        try:
            return await asyncio.shield(task)
        except NativeWorkerExited as cause:
            self._cleanup = cause.cleanup
            self._endpoint_cleanup = cause.endpoint_cleanup
            evidence = ProtectedEvidence("magnet.e02.native_exit.v1", canonical_json_bytes({
                "input_fingerprint": self._request.job_input.identity.input_fingerprint,
                "phase": phase,
            }))
            raise ObservedWorkerCrash.from_session(
                self._acknowledged, phase=phase, owner=self, runner=cause.runner,
                evidence=evidence, cause=cause,
            ) from cause
        except RunnerRequestIndeterminate as cause:
            raise AnalysisOutcomeUnresolved("Cannot establish the E02 generation outcome; retain this Attempt without repeating its calculation.") from cause

    async def retire(self):
        self._retired = True
        self._prepared = None
        task = self._phase_task
        interpreter_failure = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.wait({task})
            if task.cancelled() and self._interruption_failure is None:
                try:
                    task.result()
                except asyncio.CancelledError as interruption:
                    self._interruption_failure = independent_interruption_failure(interruption)
            elif not task.cancelled():
                failure = task.exception()
                if isinstance(failure, InterpreterRetirementError):
                    interpreter_failure = failure
                if isinstance(failure, (NativeWorkerExited, RunnerRetirementFailed)):
                    self._cleanup = failure.cleanup
                if isinstance(failure, NativeWorkerExited):
                    self._endpoint_cleanup = failure.endpoint_cleanup
        if self._interpreter_work is not None:
            owner, run_task = self._interpreter_work
            native_failure = owner.last_failure
            if isinstance(native_failure, (NativeWorkerExited, RunnerRetirementFailed)) and native_failure.cleanup is not None:
                self._cleanup = native_failure.cleanup
            if isinstance(native_failure, NativeWorkerExited) and native_failure.endpoint_cleanup is not None:
                self._endpoint_cleanup = native_failure.endpoint_cleanup
            if interpreter_failure is None and (not owner.retirement_confirmed or
                    (owner.accepted_result is not None and self._interpretation is None)):
                interpreter_failure = InterpreterRetirementError(
                    "interpreter ownership retained", owner=owner, run_task=run_task,
                    endpoints=self._processor._interpreter_endpoints,
                )
        cleanup = tuple(task for task in (self._cleanup, self._endpoint_cleanup) if task is not None)
        operations = [asyncio.shield(task) for task in cleanup]
        if interpreter_failure is not None:
            operations.append(contain_task_exit(interpreter_failure.settle))
        results = await asyncio.gather(*operations, return_exceptions=True)
        failures = [result for result in results if isinstance(result, BaseException)]
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Native worker and interpreter cleanup remain unconfirmed.", failures)

    def _retain_interpretation(self, owner, task):
        self._interpreter_work = (owner, task)

    @property
    def interpreter_diagnostic_failure(self):
        return self._interpreter_diagnostic_failure

    @property
    def interpreter_interruption_failure(self):
        return self._interruption_failure

    def _retain_interpreter_diagnostic_failure(self, failure):
        if self._interpreter_diagnostic_failure is None:
            self._interpreter_diagnostic_failure = failure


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
