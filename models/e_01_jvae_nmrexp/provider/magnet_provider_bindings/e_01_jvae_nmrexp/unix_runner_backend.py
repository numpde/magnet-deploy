"""Adapt the Unix runner session to the E01 generation backend port."""

from __future__ import annotations

import asyncio
from functools import partial
import math
from typing import cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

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
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationResult,
    E01GenerationRejected,
    E01GenerationSucceeded,
    E01GenerationTooLarge,
    E01GenerationUnavailable,
    E01ModelInputRejected,
    E01ModelInputValidation,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runner import E01Runner
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import RUNNER_REF
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    MAX_FRAME_BYTES,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    validate_ready_document,
)


class E01UnixRunnerBackend:
    """Expose E01 generation through one replaceable Unix runner boot."""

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
        request_timeout = _positive_timeout(
            request_timeout,
            name="request_timeout",
        )
        self._owner = NativeRunnerBootOwner[E01Runner](
            resource_key="model runner",
            startup_timeout=startup_timeout,
            socket_path=socket_path, role=RUNNER_REF,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_ready=partial(validate_ready_document, require_cpu=max_retries > 0),
            build_runner=partial(E01Runner, request_timeout=request_timeout),
        )

    async def ensure_ready(self) -> None:
        try:
            await self._owner.ensure_ready()
        except NativeWorkerExited as failure:
            await asyncio.shield(failure.cleanup)
            raise E01GenerationUnavailable() from failure
        except TimeoutError as error:
            raise E01GenerationUnavailable() from error

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
        report_condition,
    ) -> E01GenerationResult:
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
                raise E01GenerationIndeterminate() from error
            raise

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
        report_condition,
    ) -> E01ModelInputValidation:
        async def validate(runner):
            report_condition.require_execution()
            return await runner.validate_model_input(client_input=client_input)

        try:
            outcome, response = await self._owner.use(validate)
        except RunnerRequestIndeterminate as error:
            raise E01GenerationUnavailable() from error
        if outcome is RunnerTerminalOutcome.SUCCEEDED:
            return None
        if outcome is RunnerTerminalOutcome.REQUEST_REJECTED:
            return E01ModelInputRejected(
                ProviderDiagnosticText(cast(str, response["diagnostic"]))
            )
        raise AssertionError("model-input validation outcome was not closed")

    async def aclose(self) -> None:
        await self._owner.aclose()


def _generation_result(
    outcome: RunnerTerminalOutcome,
    response: dict[str, JsonValue],
) -> E01GenerationResult:
    match outcome:
        case RunnerTerminalOutcome.SUCCEEDED:
            return E01GenerationSucceeded(response["result_json"].encode("utf-8"))
        case RunnerTerminalOutcome.RESULT_TOO_LARGE:
            return E01GenerationTooLarge()
        case RunnerTerminalOutcome.REQUEST_REJECTED:
            if response["schema_id"] == MODEL_INPUT_REJECTED_SCHEMA_ID:
                return E01ModelInputRejected(
                    ProviderDiagnosticText(cast(str, response["diagnostic"]))
                )
            return E01GenerationRejected(
                ProviderDiagnosticText(cast(str, response["diagnostic"]))
            )
        case RunnerTerminalOutcome.EXECUTION_FAILED:
            return E01GenerationFailed(
                ProviderDiagnosticText(cast(str, response["diagnostic"]))
            )
    raise AssertionError("runner terminal outcome was not closed")


def _positive_timeout(value: object, *, name: str) -> float:
    try:
        valid = (
            type(value) in (int, float)
            and math.isfinite(value)
            and value > 0
        )
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and positive")
    return float(value)
