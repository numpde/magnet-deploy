"""Interpret one molecule/solvent and use one replaceable G01 prediction boot.

E02 supplies the runner lifetime and shared-interpreter precedent, not its
generation policy. Shared interpretation owns repair/fallback;
generic provider code owns Attempt effects and
publication policy. A caller-supplied catalog key does not establish public
API support.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import cache, partial
from hashlib import sha256

from provider_core.analysis import AnalysisFailure, AnalysisSession, AnalysisSuccess, ObservedWorkerCrash, PreparedAnalysis
from provider_core.attempt_record import ProtectedEvidence
from provider_core.conversation import independent_interruption_failure
from provider_core.task_boundary import contain_task_exit

from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_REF
from importlib.resources import files
import json
from pathlib import Path
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.result_verbosity import result_fields
from magnet_provider.analysis_contract import (
    AnalysisContractError, AnalysisOutcomeUnresolved, AnalysisRequest, AnalysisSucceeded,
    AnalysisUnavailable, ClassifiedAnalysisFailure, RunAuthority,
)
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.runner_session import (
    NativeWorkerExited,
    RunnerRequestIndeterminate,
    RunnerRetirementFailed,
    RunnerTerminalOutcome,
)
from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.interpreter import (
    InterpreterProtocolError, InterpreterRetirementError, InterpretingSession, InterpreterUnavailable,
    InterpreterUnavailableReason, interpret,
)
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider_bindings.g_01_nmr_forward.analysis_failure_policy import FailureKind
from magnet_provider_bindings.g_01_nmr_forward.runner import Runner
from magnet_provider_bindings.g_01_nmr_forward.provider_input import SourceTextError, admit_source_text
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES, encode_model_input, validate_ready_document,
)


RESULT_SCHEMA_ID = "magnet.g01.prediction_observation.v2"
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES
_INTERPRETER_PROMPT_PATH = Path(__file__).with_name("prompts") / "interpreter.md"
SUBMIT_INTERPRETATION_DESCRIPTION = (
    "Submit one molecular SMILES and one shared solvent. Resolve unambiguous molecule "
    "names/formulas and solvent aliases without changing scientific meaning or deuteration; "
    "preserve explicit SMILES. Both prediction heads use the same solvent."
)
REPORT_INTERPRETATION_PROBLEM_DESCRIPTION = (
    "Explain why you cannot produce a source-supported molecular interpretation. "
    "Ask for clarification when interpretations would change the prediction; "
    "do not reject an unambiguous molecule name or formula merely for lacking SMILES. "
    "Different requested solvents require separate jobs."
)


@cache
def _supported_solvents() -> tuple[str, ...]:
    """Read the immutable release resource on use, never during product import."""

    # The package maps the original JSON directly; ForwardInference excludes
    # its mixed/unknown categories from single-solvent prediction.
    resource = files(__package__ + ".solvent_vocabulary").joinpath("solvent_vocab.json")
    return tuple(sorted(json.loads(resource.read_text(encoding="utf-8"))["label_to_id"].keys()
                        - {"mixed", "not_known"}))


def submit_interpretation_value_schema() -> dict[str, object]:
    """Advertise the pinned release's solvent labels without copying their authority."""

    return {
        "type": "object",
        "properties": {
            "smiles": {"type": "string", "minLength": 1},
            "solvent": {"type": "string", "enum": list(_supported_solvents())},
        },
        "required": ["smiles", "solvent"],
        "additionalProperties": False,
    }


class UnixRunnerBackend:
    """Use one warm scientific boot inside its confirmed SDK child lifetime."""

    def __init__(self, *, socket_path: str, startup_timeout: float, request_timeout: float) -> None:
        self._owner = NativeRunnerBootOwner[Runner](
            resource_key="G01 prediction runner", socket_path=socket_path, role=RUNNER_REF,
            startup_timeout=startup_timeout, maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_ready=validate_ready_document,
            build_runner=partial(Runner, request_timeout=request_timeout),
        )

    async def ensure_ready(self) -> bool:
        try:
            await self._owner.ensure_ready()
        except NativeWorkerExited as failure:
            await asyncio.shield(failure.cleanup)
            return False
        except TimeoutError:
            return False
        return True

    async def aclose(self) -> None:
        await self._owner.aclose()

    async def predict(self, value: ForwardInput) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        return await self._owner.use(lambda runner: runner.predict(value))


class InterpretationCapability:
    """Admit exact fields and release-supported solvent labels before prediction."""

    @property
    def interpreter_prompt_path(self) -> Path:
        return _INTERPRETER_PROMPT_PATH

    def construct_interpretation(self, value: object, /) -> ForwardInput:
        try:
            model_input = _construct_model_input(value)
            canonical_json_bytes(encode_model_input(model_input))
        except (TypeError, ValueError) as error:
            raise InterpreterProtocolError(str(error)) from None
        return model_input


class AnalysisProcessor:
    """Interpret every source request, then predict once on the retained boot."""

    def __init__(
        self, *, analysis_kind_ref: str,
        interpreter_endpoints,
        interpretation_timeout_seconds: float, runner_backend: UnixRunnerBackend,
    ) -> None:
        if not is_analysis_kind_ref(analysis_kind_ref):
            raise ValueError("Cannot configure G01 analysis: analysis_kind_ref must be a bounded catalog key.")
        self._analysis_kind_ref = analysis_kind_ref
        self._capability = InterpretationCapability()
        self._interpreter_endpoints = interpreter_endpoints
        self._interpretation_timeout_seconds = interpretation_timeout_seconds
        self._runner_backend = runner_backend

    @property
    def analysis_kind_ref(self) -> str:
        return self._analysis_kind_ref

    async def ensure_ready(self) -> bool:
        if self._interpreter_endpoints.retry_seconds > 0:
            return False
        return await self._runner_backend.ensure_ready()

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        return _G01Session(self, authority, report_availability, wait_before_retry)

    async def _interpret_request(self, request, *, retain_interpretation=None, retain_diagnostic_failure=None, wait_for_interpreter_retirement=None):
        try:
            source_text = admit_source_text(request.job_input.specification_text)
        except SourceTextError as error:
            return ClassifiedAnalysisFailure(
                FailureKind.PROVIDER_INPUT_REJECTED.value, ProviderDiagnosticText(str(error)),
            )

        event_logging = ProviderEventLogging.load()
        try:
            interpretation = await interpret(
                source_text=source_text, capability=self._capability,
                endpoints=self._interpreter_endpoints,
                interpretation_timeout_seconds=self._interpretation_timeout_seconds,
                report_endpoint_failure=event_logging.emit,
                provider_attempt_key=request.provider_attempt_key,
                retain_interpretation=retain_interpretation,
                retain_diagnostic_failure=retain_diagnostic_failure,
                wait_for_interpreter_retirement=wait_for_interpreter_retirement,
            )
        except InterpreterUnavailable as unavailable:
            _report_interpreter_route(
                event_logging=event_logging, provider_attempt_key=request.provider_attempt_key,
                disposition="unavailable", configuration_id=None,
                attempted_configuration_ids=unavailable.attempted_configuration_ids,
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
            match unavailable.reason:
                case InterpreterUnavailableReason.PROMPT_UNAVAILABLE:
                    kind = "interpreter_prompt_unavailable"
                case InterpreterUnavailableReason.DEADLINE_EXCEEDED:
                    kind = "interpreter_deadline_exceeded"
                case InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED:
                    kind = "interpreter_endpoints_exhausted"
                case _:
                    raise AssertionError("G01 interpreter unavailability reason is not closed.")
            return AnalysisUnavailable(kind)

        _report_interpreter_route(
            event_logging=event_logging, provider_attempt_key=request.provider_attempt_key,
            disposition="submitted_interpretation", configuration_id=interpretation.configuration_id,
            attempted_configuration_ids=interpretation.attempted_configuration_ids,
        )
        return interpretation

    async def _predict_interpretation(self, request, interpretation):
        value = interpretation.value
        outcome, response = await self._runner_backend.predict(value)
        match outcome:
            case RunnerTerminalOutcome.REQUEST_REJECTED:
                return ClassifiedAnalysisFailure(
                    FailureKind.MODEL_INPUT_REJECTED.value,
                    ProviderDiagnosticText(response["diagnostic"]),
                )
            case RunnerTerminalOutcome.EXECUTION_FAILED:
                return ClassifiedAnalysisFailure(
                    FailureKind.RUNNER_EXECUTION_FAILED.value,
                    ProviderDiagnosticText(response["diagnostic"]),
                )
            case RunnerTerminalOutcome.SUCCEEDED:
                document: dict[str, JsonValue] = {
                    "schema_id": RESULT_SCHEMA_ID,
                    "provider_attempt_key": request.provider_attempt_key,
                    "model_input": encode_model_input(value),
                    "verbosity": interpretation.verbosity.value,
                    "limitations": [
                        "G01 predicts from one molecular graph and solvent. It does not generate, "
                        "select or average conformers; requested conformer counts are not applied."
                    ],
                    "interpretation": {
                        "configuration_id": interpretation.configuration_id,
                        "model": interpretation.model,
                        "attempted_configuration_ids": list(interpretation.attempted_configuration_ids),
                    },
                    "prediction": result_fields(response["result"], interpretation.verbosity,
                        low=("projected_atom_mapped_cxsmiles", "h_atom_indices",
                             "h_shifts_ppm", "h_multiplicity", "c_atom_indices", "c_shifts_ppm"),
                        medium=("h_reported_j_candidates_hz", "h_reported_j_count_probabilities")),
                }
                document = result_fields(document, interpretation.verbosity, low=(
                    "schema_id", "provider_attempt_key", "interpretation", "verbosity",
                    "model_input", "prediction", "limitations",
                ))
                result = canonical_json_bytes(document)
                if len(result) > MAX_RESULT_BYTES:
                    return ClassifiedAnalysisFailure(FailureKind.RESULT_TOO_LARGE.value)
                return AnalysisSucceeded(RESULT_SCHEMA_ID, result)
        raise AssertionError("Cannot classify G01 prediction: the runner outcome is not closed.")


class _G01Session(InterpretingSession):
    """Retain one interpretation and consume its exact prediction handle once."""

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
            raise RuntimeError("Cannot prepare G01 analysis: this session already accepted work or retired.")
        self._acknowledged = acknowledged
        self._request = AnalysisRequest(json.loads(acknowledged.start.body)["provider_attempt_key"], instructions)
        return await self._run_phase("preparing", self._prepare, report_condition)

    async def _prepare(self, report_condition):
        unavailable = False
        condition = None
        while True:
            interpretation = await self._processor._interpret_request(
                self._request, retain_interpretation=self._retain_interpretation,
                retain_diagnostic_failure=self._retain_interpreter_diagnostic_failure,
                wait_for_interpreter_retirement=self._wait_for_interpreter_retirement,
            )
            if type(interpretation) is not AnalysisUnavailable:
                break
            if not unavailable:
                if not await self._report_availability(False):
                    raise AnalysisOutcomeUnresolved("Cannot continue G01 preparation: its availability owner stopped the retry campaign.")
                unavailable = True
            if condition != interpretation.kind:
                condition = interpretation.kind
                await report_condition(condition)
            if not await self._wait_before_retry():
                raise AnalysisOutcomeUnresolved("Cannot continue G01 preparation: its retry wait ended before a verified interpretation returned.")
        if unavailable:
            if not await self._report_availability(True):
                raise AnalysisOutcomeUnresolved("Cannot accept G01 preparation: its availability owner did not permit recovery.")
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
            "magnet.g01.prepared.v1", canonical_json_bytes({"sha256": sha256(candidate).hexdigest()}),
        ))
        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if self._retired or self._prepared is None or prepared is not self._prepared:
            raise RuntimeError("Cannot execute G01 prediction: its original prepared handle is absent, consumed or retired.")
        self._prepared = None
        return await self._run_phase("running", self._execute)

    async def _execute(self):
        outcome = await self._processor._predict_interpretation(self._request, self._interpretation)
        return self._public_outcome(outcome)

    def _public_outcome(self, outcome):
        facts = {"input_fingerprint": self._request.job_input.identity.input_fingerprint}
        if type(outcome) is ClassifiedAnalysisFailure and outcome.kind == FailureKind.INTERPRETATION_EXHAUSTED.value:
            facts["interpreter_failure"] = outcome.reported_message
        evidence = ProtectedEvidence("magnet.g01.outcome.v1", canonical_json_bytes(facts))
        if type(outcome) is AnalysisSucceeded:
            if (outcome.result_schema_id != self._authority.result_schema_id
                    or len(outcome.canonical_result) > self._authority.maximum_result_bytes):
                raise AnalysisOutcomeUnresolved("Cannot publish G01 prediction: it exceeds the schema or byte allowance selected for this Attempt.")
            return AnalysisSuccess(outcome.result_schema_id, outcome.canonical_result, evidence)
        if type(outcome) is not ClassifiedAnalysisFailure:
            raise AnalysisOutcomeUnresolved("Cannot publish G01 analysis: no verified result or reviewed failure was returned.")
        try:
            resolved = self._authority.failure_policy.resolve(outcome)
        except AnalysisContractError as cause:
            raise AnalysisOutcomeUnresolved("Cannot publish G01 analysis failure: its classification has no matching reviewed publication rule.") from cause
        if resolved is None:
            raise AnalysisOutcomeUnresolved("Cannot publish G01 analysis failure: its reviewed policy requires retaining the Attempt.")
        return AnalysisFailure(resolved.failure_code, resolved.failure_message, evidence)

    async def _run_phase(self, phase, operation, *args):
        task = asyncio.create_task(contain_task_exit(operation, *args))
        self._phase_task = task
        try:
            return await asyncio.shield(task)
        except NativeWorkerExited as cause:
            self._cleanup, self._endpoint_cleanup = cause.cleanup, cause.endpoint_cleanup
            evidence = ProtectedEvidence("magnet.g01.native_exit.v1", canonical_json_bytes({
                "input_fingerprint": self._request.job_input.identity.input_fingerprint,
                "phase": phase,
            }))
            raise ObservedWorkerCrash.from_session(
                self._acknowledged, phase=phase, owner=self, runner=cause.runner,
                evidence=evidence, cause=cause,
            ) from cause
        except RunnerRequestIndeterminate as cause:
            raise AnalysisOutcomeUnresolved("Cannot establish the G01 prediction outcome; retain this Attempt without repeating its calculation.") from cause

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
        cleanups = tuple(task for task in (self._cleanup, self._endpoint_cleanup) if task is not None)
        operations = [asyncio.shield(task) for task in cleanups]
        if interpreter_failure is not None:
            operations.append(contain_task_exit(interpreter_failure.settle))
        results = await asyncio.gather(*operations, return_exceptions=True)
        failures = [error for error in results if isinstance(error, BaseException)]
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Native and interpreter cleanup did not both settle.", failures)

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


def _construct_model_input(value: object) -> ForwardInput:
    """Request both model heads with the interpreter's single unchanged solvent."""

    if type(value) is not dict or set(value) != {"smiles", "solvent"}:
        raise ValueError(
            "Cannot submit G01 interpretation: an object containing exactly smiles and solvent is required."
        )
    if type(value["solvent"]) is not str:
        raise TypeError("Cannot submit G01 interpretation: solvent must be a string.")
    if not value["solvent"] or type(value["smiles"]) is not str or not value["smiles"]:
        raise ValueError("Cannot submit G01 interpretation: smiles and solvent must be nonempty strings.")
    if value["solvent"] not in _supported_solvents():
        raise ValueError(
            "Cannot submit G01 interpretation: the supplied solvent is not a supported single-solvent label. "
            "Resolve only an unambiguous alias with the same deuteration; otherwise use "
            "report_interpretation_problem without substituting a different solvent."
        )
    return ForwardInput(
        smiles=value["smiles"], h_solvent=value["solvent"], c_solvent=value["solvent"],
    )


def _report_interpreter_route(
    *, event_logging: ProviderEventLogging, provider_attempt_key: str, disposition: str,
    configuration_id: str | None, attempted_configuration_ids: tuple[str, ...],
) -> None:
    event_logging.emit(_events.InterpreterRoute(
        provider_attempt_key=provider_attempt_key, disposition=disposition,
        configuration_id=configuration_id,
        attempted_configuration_ids=attempted_configuration_ids,
    ))
