"""Interpret one molecule/solvent and use one replaceable G01 prediction boot.

E02 supplies the runner lifetime and shared-interpreter precedent, not its
generation policy. Shared interpretation owns repair/fallback;
generic provider code owns Attempt effects and
publication policy. A caller-supplied catalog key does not establish public
API support.
"""

from __future__ import annotations

from functools import cache, partial
from importlib.resources import files
import json
from pathlib import Path
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.result_verbosity import result_fields
from magnet_provider.analysis_contract import (
    AnalysisIndeterminate, AnalysisOutcome, AnalysisRequest, AnalysisSucceeded, AnalysisUnavailable,
    ClassifiedAnalysisFailure,
)
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.attempt_progress import AttemptProgressPhase, AttemptProgressReporter
from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate, RunnerSessionClosed,
    RunnerTerminalOutcome, abandon_runner_socket, open_ready_runner_session,
)
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.interpreter import (
    InterpreterEndpoint, InterpreterProtocolError, InterpreterUnavailable,
    InterpreterUnavailableReason, ReportedInputProblem, interpret,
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
REPORT_INPUT_PROBLEM_DESCRIPTION = (
    "Explain missing, empty, ambiguous, contradictory or unsupported scientific inputs. "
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
    """Own G01's existing single runner boot, independent of interpretation."""

    def __init__(
        self, *, socket_path: str,
        startup_timeout: float, request_timeout: float,
    ) -> None:
        """Construct a closable runner backend without starting connector work.

        The boot owner allocates executor state, but no thread, pipe or socket
        here. Readiness may initiate acquisition; a reusable boot needs none.
        """

        if type(socket_path) is not str or not socket_path:
            raise TypeError(
                "Cannot configure G01 analysis: socket_path must be nonempty text."
            )
        # CPython starts executor workers on submit(), not construction, so
        # the first connector acquisition remains in ensure_ready().
        # https://github.com/python/cpython/blob/v3.11.15/Lib/concurrent/futures/thread.py#L114-L185
        # https://github.com/python/cpython/blob/v3.12.12/Lib/concurrent/futures/thread.py#L117-L188
        self._owner = SingleRunnerBootOwner[Runner](
            resource_key="G01 prediction runner",
            startup_timeout=startup_timeout,
            open_boot=partial(_open_runner_boot, socket_path, request_timeout),
        )

    async def ensure_ready(self) -> bool:
        """Attach or replace a boot; return false when runner attachment times out."""

        try:
            await self._owner.ensure_ready()
        except TimeoutError:
            return False
        return True

    async def aclose(self) -> None:
        """Join attachment, prediction and socket retirement exactly as E02 does."""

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
        interpreter_endpoints: tuple[InterpreterEndpoint, ...],
        interpretation_timeout_seconds: float, runner_backend: UnixRunnerBackend,
    ) -> None:
        if not is_analysis_kind_ref(analysis_kind_ref):
            raise ValueError("Cannot configure G01 analysis: analysis_kind_ref must be a bounded catalog key.")
        if type(interpreter_endpoints) is not tuple or not interpreter_endpoints:
            raise TypeError("Cannot configure G01 interpretation: a nonempty endpoint tuple is required.")
        self._analysis_kind_ref = analysis_kind_ref
        self._capability = InterpretationCapability()
        self._interpreter_endpoints = interpreter_endpoints
        self._interpretation_timeout_seconds = interpretation_timeout_seconds
        self._runner_backend = runner_backend

    @property
    def analysis_kind_ref(self) -> str:
        return self._analysis_kind_ref

    async def ensure_ready(self) -> bool:
        return await self._runner_backend.ensure_ready()

    async def process(
        self, request: AnalysisRequest, /, *, progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        """Predict once on a ready boot; publication remains the caller's decision.

        Interpretation precedes prediction transmission. Lost or invalid runner replies cannot
        authorize a retry. The publication policy admits reviewed rejection
        text and worker-owned execution diagnostics, not arbitrary exceptions.
        A complete result too large for the provider is a determinate projection
        failure, not a runner execution failure or retry-safe unavailability.
        """

        await progress.report(AttemptProgressPhase.PREPARING)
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
            )
        except ReportedInputProblem as problem:
            _report_interpreter_route(
                event_logging=event_logging, provider_attempt_key=request.provider_attempt_key,
                disposition="reported_input_problem", configuration_id=problem.configuration_id,
                attempted_configuration_ids=problem.attempted_configuration_ids,
            )
            return ClassifiedAnalysisFailure(FailureKind.REPORTED_INPUT_PROBLEM.value, problem.message)
        except InterpreterUnavailable as unavailable:
            _report_interpreter_route(
                event_logging=event_logging, provider_attempt_key=request.provider_attempt_key,
                disposition="unavailable", configuration_id=None,
                attempted_configuration_ids=unavailable.attempted_configuration_ids,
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
        value = interpretation.value
        await progress.report(AttemptProgressPhase.RUNNING)
        try:
            outcome, response = await self._runner_backend.predict(value)
        except RunnerRequestIndeterminate:
            return AnalysisIndeterminate()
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
            "report_input_problem without substituting a different solvent."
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


def _open_runner_boot(
    socket_path: str, request_timeout: float, *, startup_deadline: float, interrupt_fd: int,
) -> Runner:
    """Transfer one ready socket to Runner, retaining partial-acquisition cleanup."""

    while True:
        try:
            connection = open_ready_runner_session(
                socket_path, startup_deadline=startup_deadline,
                maximum_frame_bytes=MAX_FRAME_BYTES,
                validate_ready=validate_ready_document, interrupt_fd=interrupt_fd,
            )
            break
        except RunnerSessionClosed:
            continue
    try:
        return Runner(connection, request_timeout=request_timeout)
    except BaseException:
        abandon_runner_socket(connection)
        raise
