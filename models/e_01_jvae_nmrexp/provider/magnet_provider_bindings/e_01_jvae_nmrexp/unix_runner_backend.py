"""Adapt the Unix runner session to the E01 generation backend port."""

from __future__ import annotations

from functools import partial
import math
from typing import cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import (
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSessionClosed,
    RunnerTerminalOutcome,
    abandon_runner_socket,
    open_ready_runner_session as _open_ready_runner_session,
)
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GeneratedCandidate,
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationResult,
    E01GenerationRejected,
    E01GenerationSucceeded,
    E01GenerationUnavailable,
    E01ModelInputRejected,
    E01ModelInputValidation,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runner import E01Runner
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
        self._owner = SingleRunnerBootOwner[E01Runner](
            resource_key="model runner",
            startup_timeout=startup_timeout,
            open_boot=partial(
                _open_e01_boot,
                socket_path,
                request_timeout,
            ),
        )

    async def ensure_ready(self) -> None:
        try:
            await self._owner.ensure_ready()
        except TimeoutError as error:
            raise E01GenerationUnavailable() from error

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> E01GenerationResult:
        try:
            outcome, response = await self._owner.use(
                lambda runner: runner.generate(
                    client_input=client_input,
                    generation_intent=generation_intent,
                    provider_attempt_key=provider_attempt_key,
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
            candidates = cast(
                list[dict[str, JsonValue]],
                response["candidates"],
            )
            return E01GenerationSucceeded(
                candidates=tuple(
                    E01GeneratedCandidate(
                        text=cast(str, candidate["text"]),
                        token_ids=(
                            tuple(cast(list[int], candidate["token_ids"]))
                            if "token_ids" in candidate
                            else None
                        ),
                        tokens=(
                            tuple(cast(list[str], candidate["tokens"]))
                            if "tokens" in candidate
                            else None
                        ),
                    )
                    for candidate in candidates
                ),
                decode=_detached_json_object(response["decode"]),
                model_input=_detached_json_object(response["model_input"]),
                seed=cast(int, response["seed"]),
            )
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


def _detached_json_object(value: JsonValue) -> dict[str, JsonValue]:
    snapshot = parse_canonical_json_bytes(canonical_json_bytes(value))
    return cast(dict[str, JsonValue], snapshot)


def _open_e01_boot(
    socket_path: str,
    request_timeout: float,
    *,
    startup_deadline: float,
    interrupt_fd: int,
) -> E01Runner:
    while True:
        try:
            connection = _open_ready_runner_session(
                socket_path,
                startup_deadline=startup_deadline,
                maximum_frame_bytes=MAX_FRAME_BYTES,
                validate_ready=validate_ready_document,
                interrupt_fd=interrupt_fd,
            )
            break
        except RunnerSessionClosed:
            continue
    try:
        return E01Runner(connection, request_timeout=request_timeout)
    except BaseException:
        abandon_runner_socket(connection)
        raise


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
