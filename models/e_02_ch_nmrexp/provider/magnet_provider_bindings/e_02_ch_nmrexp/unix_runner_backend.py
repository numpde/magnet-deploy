"""Adapt the Unix runner session to the generation backend port."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import cast

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import (
    JsonValue,
)
from magnet_provider.runner_session import (
    NativeWorkerExited,
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)
from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GenerationExecutionFailed,
    GenerationInputRejected,
    GenerationInputValidation,
    GenerationIndeterminate,
    GenerationResult,
    GenerationRequestRejected,
    GenerationSucceeded,
    GenerationTooLarge,
    GenerationUnavailable,
)
from magnet_provider_bindings.e_02_ch_nmrexp.runner import Runner
from magnet_runner_contracts.runner_e_02_ch_nmrexp.identity import RUNNER_REF
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    MAX_FRAME_BYTES,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    validate_ready_document,
)


class UnixRunnerBackend:
    """Expose generation through one replaceable Unix runner boot."""

    def __init__(
        self,
        *,
        socket_path: str,
        startup_timeout: float,
        request_timeout: float,
    ) -> None:
        if type(socket_path) is not str or not socket_path:
            raise TypeError("socket_path must be non-empty text")
        self._owner = NativeRunnerBootOwner[Runner](
            resource_key="1H/13C runner",
            startup_timeout=startup_timeout,
            socket_path=socket_path, role=RUNNER_REF,
            maximum_frame_bytes=MAX_FRAME_BYTES, validate_ready=validate_ready_document,
            build_runner=partial(Runner, request_timeout=request_timeout),
        )

    async def ensure_ready(self) -> None:
        try:
            await self._owner.ensure_ready()
        except NativeWorkerExited as failure:
            await asyncio.shield(failure.cleanup)
            raise GenerationUnavailable() from failure
        except TimeoutError as error:
            raise GenerationUnavailable() from error

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
    ) -> GenerationResult:
        try:
            outcome, response = await self._owner.use(
                lambda runner: runner.generate(
                    client_input=client_input,
                    provider_attempt_key=provider_attempt_key,
                    result_context=result_context,
                    maximum_result_bytes=maximum_result_bytes,
                    verbosity=verbosity,
                )
            )
        except RunnerRequestIndeterminate as error:
            raise GenerationIndeterminate() from error
        return _generation_result(outcome, response)

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
    ) -> GenerationInputValidation:
        try:
            outcome, response = await self._owner.use(
                lambda runner: runner.validate_model_input(
                    client_input=client_input,
                )
            )
        except RunnerRequestIndeterminate as error:
            # Validation has no model or provider mutation. Losing its reply
            # is retryable unavailability, unlike an uncertain generation.
            raise GenerationUnavailable() from error
        if outcome is RunnerTerminalOutcome.SUCCEEDED:
            return None
        if outcome is RunnerTerminalOutcome.REQUEST_REJECTED:
            return GenerationInputRejected(
                ProviderDiagnosticText(cast(str, response["diagnostic"]))
            )
        raise AssertionError("model-input validation outcome was not closed")

    async def aclose(self) -> None:
        await self._owner.aclose()


def _generation_result(
    outcome: RunnerTerminalOutcome,
    response: dict[str, JsonValue],
) -> GenerationResult:
    match outcome:
        case RunnerTerminalOutcome.SUCCEEDED:
            return GenerationSucceeded(response["result_json"].encode("utf-8"))
        case RunnerTerminalOutcome.RESULT_TOO_LARGE:
            return GenerationTooLarge()
        case RunnerTerminalOutcome.REQUEST_REJECTED:
            return _request_rejection(response)
        case RunnerTerminalOutcome.EXECUTION_FAILED:
            return GenerationExecutionFailed(
                ProviderDiagnosticText(cast(str, response["diagnostic"]))
            )
    raise AssertionError("runner terminal outcome was not closed")


def _request_rejection(
    response: dict[str, JsonValue],
) -> GenerationInputRejected | GenerationRequestRejected:
    if response["schema_id"] == MODEL_INPUT_REJECTED_SCHEMA_ID:
        return GenerationInputRejected(
            ProviderDiagnosticText(cast(str, response["diagnostic"]))
        )
    return GenerationRequestRejected(
        ProviderDiagnosticText(cast(str, response["diagnostic"]))
    )
