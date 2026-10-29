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
    RunnerPriorFailure,
    RunnerTerminalOutcome,
)
from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import RunnerGenerationRetryStarted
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
        max_retries: int,
    ) -> None:
        if type(max_retries) is not int or max_retries not in (0, 1):
            raise ValueError("Cannot configure scientific retries: max_retries must be 0 or 1.")
        self._max_retries = max_retries
        if type(socket_path) is not str or not socket_path:
            raise TypeError("socket_path must be non-empty text")
        self._owner = NativeRunnerBootOwner[Runner](
            resource_key="1H/13C runner",
            startup_timeout=startup_timeout,
            socket_path=socket_path, role=RUNNER_REF,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_ready=partial(validate_ready_document, require_cpu=max_retries > 0),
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
        report_condition,
    ) -> GenerationResult:
        first_failure = None
        initial_settled = False

        def retain_failure(outcome, response):
            nonlocal first_failure
            if first_failure is None and outcome is RunnerTerminalOutcome.EXECUTION_FAILED:
                first_failure = _generation_result(outcome, response)

        async def execute(runner, lifecycle):
            report_condition.require_execution()
            outcome, response = await runner.generate(
                client_input=client_input,
                provider_attempt_key=provider_attempt_key,
                result_context=result_context,
                maximum_result_bytes=maximum_result_bytes,
                verbosity=verbosity,
            )
            retain_failure(outcome, response)
            return outcome, response, lifecycle

        try:
            if self._max_retries == 0:
                async def initial(runner):
                    report_condition.require_execution()
                    outcome, response = await runner.generate(
                        client_input=client_input,
                        provider_attempt_key=provider_attempt_key,
                        result_context=result_context,
                        maximum_result_bytes=maximum_result_bytes,
                        verbosity=verbosity,
                    )
                    retain_failure(outcome, response)
                    return outcome, response
                outcome, response = await self._owner.use(initial)
                initial_settled = True
                return first_failure if first_failure is not None else _generation_result(outcome, response)
            outcome, response, original = await self._owner.use_with_lifecycle(execute)
            initial_settled = True
            first = first_failure if first_failure is not None else _generation_result(outcome, response)
            if (outcome is not RunnerTerminalOutcome.EXECUTION_FAILED
                    or response["failure_kind"] != "model_operation"
                    or self._owner.is_closed):
                return first
            try:
                report_condition.require_execution()
                ProviderEventLogging.load().emit(RunnerGenerationRetryStarted(
                    provider_attempt_key=provider_attempt_key,
                    reason="execution_failed",
                    diagnostic=diagnostic_text(first.diagnostic),
                ))
                report_condition.require_execution()
                await self._owner.ensure_ready()

                async def retry(runner, lifecycle):
                    return await execute(runner, lifecycle)

                outcome, response, _ = await self._owner.use_replacement(original, retry)
                return _generation_result(outcome, response)
            except BaseException as error:
                # Keep the original result even if logging, stop, replacement,
                # cancellation or the second exchange fails independently.
                prior = RunnerPriorFailure(first)
                if error.__cause__ is None:
                    raise error from prior
                raise error from BaseExceptionGroup(
                    "First model failure and independent retry evidence.",
                    (prior, error.__cause__),
                )
        except BaseException as error:
            if first_failure is not None and not initial_settled:
                prior = RunnerPriorFailure(first_failure)
                if error.__cause__ is None:
                    error.__cause__ = prior
                else:
                    error.__cause__ = BaseExceptionGroup(
                        "First model failure and independent retirement evidence.",
                        (prior, error.__cause__),
                    )
            if isinstance(error, RunnerRequestIndeterminate):
                raise GenerationIndeterminate() from error
            raise

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
        report_condition,
    ) -> GenerationInputValidation:
        async def validate(runner):
            report_condition.require_execution()
            return await runner.validate_model_input(client_input=client_input)

        try:
            outcome, response = await self._owner.use(validate)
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
