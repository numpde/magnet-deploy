"""Own E01 input admission and result projection around semantic ports.

This module supplies the E01 prompt and typed constructor, then maps generic
interpreter and generation outcomes into classified analysis outcomes. Job/Attempt
mutations, operational retry pacing, and terminal publication remain generic.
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
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import encode_model_input

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)

from magnet_provider.analysis_contract import (
    AnalysisContractError,
    AnalysisOutcomeUnresolved,
    RunAuthority,
    AnalysisUnavailable,
    AnalysisRequest,
    AnalysisSucceeded,
    ClassifiedAnalysisFailure,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    E01FailureKind,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationBackend,
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationSucceeded,
    E01GenerationTooLarge,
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
    InterpreterProtocolError,
    InterpreterRetirementError,
    InterpretingSession,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    interpret,
)


RESULT_SCHEMA_ID = "magnet.e01.generation_observation.v4"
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
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Use when you cannot produce a complete source-supported interpretation. "
    "Explain the difficulty, including any molecular formula, solvent, frequency "
    "or proton-NMR peak information that needs clarification."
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

    def construct_interpretation(self, value: object, /) -> Client1HNmrInput:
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
        return interpretation


class E01AnalysisProcessor:
    """Apply E01 admission to verified freeform input, then produce an outcome.

    Each session retains its admitted input and executes it once. Preparation
    owns retry-safe unavailability; the SDK owns Attempt progress and publication.
    """

    def __init__(
        self,
        *,
        interpreter_endpoints,
        interpretation_timeout_seconds: float,
        generation_backend: E01GenerationBackend,
    ) -> None:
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
        if self._interpreter_endpoints.retry_seconds > 0:
            return False
        try:
            await self._generation_backend.ensure_ready()
        except E01GenerationUnavailable:
            # A bounded absence of a loaded boot is retryable before Server A
            # admits the attempt. Every other attachment failure is drift or a
            # broken local invariant and must remain fatal to the controller.
            return False
        return True

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        return _E01Session(self, authority, report_availability, wait_before_retry)

    async def _interpret_request(self, request: AnalysisRequest, report_condition, *, retain_interpretation=None, retain_diagnostic_failure=None, wait_for_interpreter_retirement=None):
        event_logging = ProviderEventLogging.load()
        try:
            source_text = admit_provider_input(
                request.job_input.specification_text
            )
        except ProviderInputError as error:
            return ClassifiedAnalysisFailure(
                E01FailureKind.PROVIDER_INPUT_REJECTED.value,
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
            if unavailable.reason is InterpreterUnavailableReason.INPUT_CONTEXT_REJECTED:
                return ClassifiedAnalysisFailure(
                    E01FailureKind.INTERPRETATION_CONTEXT_REJECTED.value,
                    ProviderDiagnosticText(core_failure_diagnostic(unavailable, maximum_chars=1024)),
                )
            if unavailable.reason in (
                InterpreterUnavailableReason.DEADLINE_EXCEEDED,
                InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
            ):
                return ClassifiedAnalysisFailure(
                    E01FailureKind.INTERPRETATION_EXHAUSTED.value,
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
            attempted_configuration_ids=(
                interpretation.attempted_configuration_ids
            ),
        )
        return interpretation

    async def _generate_interpretation(self, request, interpretation, report_condition):
        interpreted = interpretation.value
        try:
            generation = await self._generation_backend.generate(
                client_input=interpreted,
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
        except E01GenerationIndeterminate as cause:
            raise AnalysisOutcomeUnresolved(
                "Cannot establish the E01 generation outcome; retain this Attempt without repeating its calculation."
            ) from cause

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
            case E01GenerationTooLarge():
                return ClassifiedAnalysisFailure(E01FailureKind.RESULT_TOO_LARGE.value)
            case E01GenerationSucceeded():
                return AnalysisSucceeded(RESULT_SCHEMA_ID, generation.canonical_result)
            case _:
                raise RuntimeError("unexpected generation result")

    async def _admit_model_input(self, interpreted: Client1HNmrInput, *, report_condition) -> None:
        admission = await self._generation_backend.validate_model_input(
            client_input=interpreted,
            report_condition=report_condition,
        )
        match admission:
            case None:
                return
            case E01ModelInputRejected(diagnostic=diagnostic):
                raise InterpretationCandidateRejected(diagnostic)
            case _:
                raise RuntimeError("unexpected model-input validation result")


class _E01Session(InterpretingSession):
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
            raise RuntimeError("Cannot prepare E01 analysis: this session already accepted work or retired.")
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
                    raise AnalysisOutcomeUnresolved("Cannot continue E01 preparation: its availability owner stopped the retry campaign.")
                unavailable = True
            if condition != interpretation.kind:
                condition = interpretation.kind
                await report_condition(condition)
            if not await self._wait_before_retry():
                raise AnalysisOutcomeUnresolved("Cannot continue E01 preparation: its retry wait ended before a verified interpretation returned.")
        if unavailable:
            if not await self._report_availability(True):
                raise AnalysisOutcomeUnresolved("Cannot accept E01 preparation: its availability owner did not permit recovery.")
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
            "magnet.e01.prepared.v1", canonical_json_bytes({"sha256": sha256(candidate).hexdigest()}),
        ))
        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if self._retired or self._prepared is None or prepared is not self._prepared:
            raise RuntimeError("Cannot execute E01 generation: its original prepared handle is absent, consumed or retired.")
        self._prepared = None
        return await self._run_phase("running", self._execute, report_condition)

    async def _execute(self, report_condition):
        outcome = await self._processor._generate_interpretation(self._request, self._interpretation, report_condition)
        if type(outcome) is AnalysisUnavailable:
            raise AnalysisOutcomeUnresolved(
                "Cannot publish E01 generation: the runner rejected an input admitted during preparation. "
                "Retain this Attempt without repeating its calculation."
            )
        return self._public_outcome(outcome)

    def _public_outcome(self, outcome):
        facts = {"input_fingerprint": self._request.job_input.identity.input_fingerprint}
        if type(outcome) is ClassifiedAnalysisFailure and outcome.kind == E01FailureKind.INTERPRETATION_EXHAUSTED.value:
            facts["interpreter_failure"] = outcome.reported_message
        evidence = ProtectedEvidence("magnet.e01.outcome.v1", canonical_json_bytes(facts))
        if type(outcome) is AnalysisSucceeded:
            if (outcome.result_schema_id != self._authority.result_schema_id
                    or len(outcome.canonical_result) > self._authority.maximum_result_bytes):
                raise AnalysisOutcomeUnresolved("Cannot publish E01 generation: it exceeds the schema or byte allowance selected for this Attempt.")
            return AnalysisSuccess(outcome.result_schema_id, outcome.canonical_result, evidence)
        if type(outcome) is not ClassifiedAnalysisFailure:
            raise AnalysisOutcomeUnresolved("Cannot publish E01 analysis: no verified result or reviewed failure was returned.")
        try:
            resolved = self._authority.failure_policy.resolve(outcome)
        except AnalysisContractError as cause:
            raise AnalysisOutcomeUnresolved("Cannot publish E01 analysis failure: its classification has no matching reviewed publication rule.") from cause
        if resolved is None:
            raise AnalysisOutcomeUnresolved("Cannot publish E01 analysis failure: its reviewed policy requires retaining the Attempt.")
        return AnalysisFailure(resolved.failure_code, resolved.failure_message, evidence)

    async def _run_phase(self, phase, operation, *args):
        task = asyncio.create_task(contain_task_exit(operation, *args))
        self._phase_task = task
        try:
            return await asyncio.shield(task)
        except NativeWorkerExited as cause:
            self._cleanup = cause.cleanup
            self._endpoint_cleanup = cause.endpoint_cleanup
            evidence = ProtectedEvidence("magnet.e01.native_exit.v1", canonical_json_bytes({
                "input_fingerprint": self._request.job_input.identity.input_fingerprint,
                "phase": phase,
            }))
            raise ObservedWorkerCrash.from_session(
                self._acknowledged, phase=phase, owner=self, runner=cause.runner,
                evidence=evidence, cause=cause,
            ) from cause
        except RunnerRequestIndeterminate as cause:
            raise AnalysisOutcomeUnresolved("Cannot establish the E01 generation outcome; retain this Attempt without repeating its calculation.") from cause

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
    """Render bounded route IDs in Docker logs; model content stays private."""

    event_logging.emit(
        _events.InterpreterRoute(
            provider_attempt_key=provider_attempt_key,
            disposition=disposition,
            configuration_id=configuration_id,
            attempted_configuration_ids=attempted_configuration_ids,
        )
    )
