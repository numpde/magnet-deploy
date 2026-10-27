"""Own one serial G01 prediction session with a loaded runner boot.

Adapt E02's RunnerSession ownership, omitting generation policy and seeds.
The installed G01 contract owns framing and results; this adapter owns request
identity and retires the boot after a reported execution failure.
"""

from __future__ import annotations

import socket

from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import RunnerSession, RunnerTerminalOutcome
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    PREDICT_REQUEST_SCHEMA_ID,
    encode_model_input,
    validate_predict_response,
)


class Runner:
    """Lend one ready stream for serial predictions, never replaying a request."""

    def __init__(self, connection: socket.socket, *, request_timeout: float, lifecycle=None) -> None:
        self._session = RunnerSession(
            connection,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_response=validate_predict_response,
            request_timeout=request_timeout,
            lifecycle=lifecycle,
        )
        self._next_request_id = 1

    @property
    def is_reusable(self) -> bool:
        """Report local retirement or request-ID exhaustion, not peer liveness."""

        return not self._session.is_retired and self._next_request_id <= MAX_REQUEST_ID

    def observe_reusability(self) -> None:
        """Let the shared session retire a stream with already-visible idle EOF."""

        self._session.retire_if_idle_peer_closed()

    async def aclose(self) -> None:
        """Interrupt and join owned I/O before releasing the stream."""

        await self._session.aclose()

    async def predict(
        self, value: ForwardInput, /,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        """Exchange one typed input; execution failure makes this boot unusable."""

        model_input = encode_model_input(value)
        if self._next_request_id > MAX_REQUEST_ID:
            raise RuntimeError(
                "Cannot send G01 prediction: this boot has exhausted its request IDs."
            )
        request: dict[str, JsonValue] = {
            "schema_id": PREDICT_REQUEST_SCHEMA_ID,
            "request_id": self._next_request_id,
            "model_input": model_input,
        }
        self._next_request_id += 1
        outcome, response = await self._session.exchange(request)
        if outcome is RunnerTerminalOutcome.EXECUTION_FAILED:
            self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)
