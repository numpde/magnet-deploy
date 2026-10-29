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
    RunnerTerminalOutcome,
)
from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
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
    ) -> None:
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
            maximum_frame_bytes=MAX_FRAME_BYTES, validate_ready=validate_ready_document,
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
    ) -> E01GenerationResult:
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
            raise E01GenerationIndeterminate() from error
        return _generation_result(outcome, response)

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
    ) -> E01ModelInputValidation:
        try:
            outcome, response = await self._owner.use(
                lambda runner: runner.validate_model_input(client_input=client_input)
            )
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
