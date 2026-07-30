"""Bind the generic single-runner owner to the E01 runner contract."""

from __future__ import annotations

from functools import partial
import math

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import (
    RunnerSessionClosed,
    RunnerTerminalOutcome,
    abandon_runner_socket,
    open_ready_runner_session as _open_ready_runner_session,
)
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runner import E01Runner
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    MAX_FRAME_BYTES,
    validate_ready_document,
)


class E01RunnerBootOwner:
    """Expose E01 generation through one generic replaceable-boot owner."""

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
            resource_key="E01 runner",
            startup_timeout=startup_timeout,
            open_boot=partial(
                _open_e01_boot,
                socket_path,
                request_timeout,
            ),
        )

    async def ensure_ready(self) -> None:
        await self._owner.ensure_ready()

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        return await self._owner.use(
            lambda runner: runner.generate(
                client_input=client_input,
                generation_intent=generation_intent,
                provider_attempt_key=provider_attempt_key,
            )
        )

    async def aclose(self) -> None:
        await self._owner.aclose()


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
