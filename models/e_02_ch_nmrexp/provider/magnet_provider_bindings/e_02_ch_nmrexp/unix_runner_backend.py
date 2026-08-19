"""Adapt the Unix runner session to the generation backend port."""

from __future__ import annotations

from functools import partial
from typing import cast

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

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
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GeneratedCandidate,
    GenerationFailure,
    GenerationIndeterminate,
    GenerationResult,
    GenerationSucceeded,
    GenerationUnavailable,
)
from magnet_provider_bindings.e_02_ch_nmrexp.runner import Runner
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    MAX_FRAME_BYTES,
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
        self._owner = SingleRunnerBootOwner[Runner](
            resource_key="1H/13C runner",
            startup_timeout=startup_timeout,
            open_boot=partial(
                _open_runner_boot,
                socket_path,
                request_timeout,
            ),
        )

    async def ensure_ready(self) -> None:
        try:
            await self._owner.ensure_ready()
        except TimeoutError:
            raise GenerationUnavailable() from None

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
    ) -> GenerationResult:
        try:
            outcome, response = await self._owner.use(
                lambda runner: runner.generate(
                    client_input=client_input,
                    provider_attempt_key=provider_attempt_key,
                )
            )
        except RunnerRequestIndeterminate:
            raise GenerationIndeterminate() from None
        return _generation_result(outcome, response)

    async def aclose(self) -> None:
        await self._owner.aclose()


def _generation_result(
    outcome: RunnerTerminalOutcome,
    response: dict[str, JsonValue],
) -> GenerationResult:
    match outcome:
        case RunnerTerminalOutcome.SUCCEEDED:
            candidates = cast(list[dict[str, JsonValue]], response["candidates"])
            return GenerationSucceeded(
                candidates=tuple(
                    GeneratedCandidate(cast(str, candidate["smiles"]))
                    for candidate in candidates
                ),
                decode=_detached_json_object(response["decode"]),
                model_input=_detached_json_object(response["model_input"]),
                seed=cast(int, response["seed"]),
            )
        case RunnerTerminalOutcome.REQUEST_REJECTED:
            return GenerationFailure.REQUEST_REJECTED
        case RunnerTerminalOutcome.EXECUTION_FAILED:
            return GenerationFailure.EXECUTION_FAILED
    raise AssertionError("runner terminal outcome was not closed")


def _detached_json_object(value: JsonValue) -> dict[str, JsonValue]:
    snapshot = parse_canonical_json_bytes(canonical_json_bytes(value))
    return cast(dict[str, JsonValue], snapshot)


def _open_runner_boot(
    socket_path: str,
    request_timeout: float,
    *,
    startup_deadline: float,
    interrupt_fd: int,
) -> Runner:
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
        return Runner(connection, request_timeout=request_timeout)
    except BaseException:
        abandon_runner_socket(connection)
        raise
