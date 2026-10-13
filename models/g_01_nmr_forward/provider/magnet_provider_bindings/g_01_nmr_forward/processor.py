"""Adapt verified structured Job text to one replaceable G01 prediction boot.

E02 supplies the serial runner lifetime precedent, not its LLM interpretation
or generation policy. Generic provider code still owns Attempt effects and
publication policy. A caller-supplied catalog key does not establish public
API support.
"""

from __future__ import annotations

from functools import partial
import json
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.analysis_contract import (
    AnalysisIndeterminate, AnalysisOutcome, AnalysisRequest, AnalysisSucceeded,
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
from magnet_provider_bindings.g_01_nmr_forward.analysis_failure_policy import FailureKind
from magnet_provider_bindings.g_01_nmr_forward.runner import Runner
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES, encode_model_input, validate_ready_document,
)


RESULT_SCHEMA_ID = "magnet.g01.prediction_observation.v1"
MAX_RESULT_BYTES = MAX_CANONICAL_RESULT_BYTES


class AnalysisProcessor:
    """Process structured requests; readiness and close own one runner lifetime."""

    def __init__(
        self, *, analysis_kind_ref: str, socket_path: str,
        startup_timeout: float, request_timeout: float,
    ) -> None:
        """Construct a closable processor without starting connector work.

        The boot owner allocates executor state, but no thread, pipe or socket
        here. Readiness may initiate acquisition; a reusable boot needs none.
        """

        if not is_analysis_kind_ref(analysis_kind_ref):
            raise ValueError(
                "Cannot configure G01 analysis: analysis_kind_ref must be a bounded "
                "lower-snake catalog key."
            )
        if type(socket_path) is not str or not socket_path:
            raise TypeError(
                "Cannot configure G01 analysis: socket_path must be nonempty text."
            )
        self._analysis_kind_ref = analysis_kind_ref
        # CPython starts executor workers on submit(), not construction, so
        # the first connector acquisition remains in ensure_ready().
        # https://github.com/python/cpython/blob/v3.11.15/Lib/concurrent/futures/thread.py#L114-L185
        # https://github.com/python/cpython/blob/v3.12.12/Lib/concurrent/futures/thread.py#L117-L188
        self._owner = SingleRunnerBootOwner[Runner](
            resource_key="G01 prediction runner",
            startup_timeout=startup_timeout,
            open_boot=partial(_open_runner_boot, socket_path, request_timeout),
        )

    @property
    def analysis_kind_ref(self) -> str:
        """Return the binding's declared key without asserting catalog availability."""

        return self._analysis_kind_ref

    async def ensure_ready(self) -> bool:
        """Attach or replace a boot; return false when runner attachment times out."""

        try:
            await self._owner.ensure_ready()
        except TimeoutError:
            return False
        return True

    async def interrupt(self) -> None:
        """Stop local runner I/O before the generic owner joins analysis work."""

        await self.aclose()

    async def aclose(self) -> None:
        """Join attachment, prediction and socket retirement exactly as E02 does."""

        await self._owner.aclose()

    async def process(
        self, request: AnalysisRequest, /, *, progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        """Predict once on a ready boot; publication remains the caller's decision.

        Input rejection precedes transmission. Lost or invalid replies cannot
        authorize a retry. The publication policy admits reviewed rejection
        text and worker-owned execution diagnostics, not arbitrary exceptions.
        A complete result too large for the provider is a determinate projection
        failure, not a runner execution failure or retry-safe unavailability.
        """

        await progress.report(AttemptProgressPhase.PREPARING)
        try:
            value = _decode_job_input(json.loads(
                request.job_input.specification_text,
                object_pairs_hook=_unique_object,
            ))
            # Verified text can still contain an escaped lone surrogate. Check
            # the decoded input's exact wire representation before prediction transmission.
            canonical_json_bytes(encode_model_input(value))
        except (TypeError, ValueError, RecursionError):
            return ClassifiedAnalysisFailure(FailureKind.PROVIDER_INPUT_REJECTED.value)

        await progress.report(AttemptProgressPhase.RUNNING)
        try:
            outcome, response = await self._owner.use(lambda runner: runner.predict(value))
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
                    "prediction": response["result"],
                }
                result = canonical_json_bytes(document)
                if len(result) > MAX_RESULT_BYTES:
                    return ClassifiedAnalysisFailure(FailureKind.RESULT_TOO_LARGE.value)
                return AnalysisSucceeded(RESULT_SCHEMA_ID, result)
        raise AssertionError("Cannot classify G01 prediction: the runner outcome is not closed.")


def _decode_job_input(value: JsonValue) -> ForwardInput:
    """Request both model heads with the Job's single unchanged solvent label."""

    if type(value) is not dict or set(value) != {"smiles", "solvent"}:
        raise ValueError(
            "Cannot read G01 job input: an object containing exactly smiles and solvent is required."
        )
    if type(value["solvent"]) is not str:
        raise TypeError("Cannot read G01 job input: solvent must be a string.")
    return ForwardInput(
        smiles=value["smiles"], h_solvent=value["solvent"], c_solvent=value["solvent"],
    )


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    """Reject ambiguous names without including the name or source in errors."""

    value: dict[str, JsonValue] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Cannot read G01 job input: JSON object names must not repeat.")
        value[key] = item
    return value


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
