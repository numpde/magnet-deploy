"""Own one serial session with a loaded model-runner boot."""

from __future__ import annotations

from hashlib import sha256
import socket
from typing import cast

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import RunnerSession, RunnerTerminalOutcome
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    MAX_SEED,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    encode_model_input,
    validate_runner_response,
)


class Runner:
    """Project typed input through one serial, ready model boot."""

    def __init__(
        self,
        connection: socket.socket,
        *,
        request_timeout: float,
        lifecycle=None,
    ) -> None:
        self._session = RunnerSession(
            connection,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_response=validate_runner_response,
            request_timeout=request_timeout,
            lifecycle=lifecycle,
        )
        self._next_request_id = 1

    @property
    def is_reusable(self) -> bool:
        return (
            not self._session.is_retired
            and self._next_request_id <= MAX_REQUEST_ID
        )

    async def aclose(self) -> None:
        await self._session.aclose()

    def observe_reusability(self) -> None:
        self._session.retire_if_idle_peer_closed()

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        request: dict[str, JsonValue] = {
            "decode": _decode_policy(),
            "model_input": encode_model_input(client_input),
            "request_id": self._take_request_id(),
            "result_context": result_context,
            "maximum_result_bytes": maximum_result_bytes,
            "verbosity": verbosity.value,
            "schema_id": GENERATE_REQUEST_SCHEMA_ID,
            "seed": _seed_for(provider_attempt_key),
        }
        outcome, response = await self._session.exchange(request)
        if outcome is RunnerTerminalOutcome.EXECUTION_FAILED:
            self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        """Ask the loaded model contract to admit one interpreted input."""

        request = {
            "model_input": encode_model_input(client_input),
            "request_id": self._take_request_id(),
            "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
        }
        outcome, response = await self._session.exchange(request)
        return outcome, cast(dict[str, JsonValue], response)

    def _take_request_id(self) -> int:
        if self._next_request_id > MAX_REQUEST_ID:
            raise RuntimeError("runner request ids are exhausted")
        request_id = self._next_request_id
        self._next_request_id += 1
        return request_id


def _seed_for(provider_attempt_key: str) -> int:
    digest = sha256(
        b"magnet.e02.seed.v1\0" + provider_attempt_key.encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") & MAX_SEED


def _decode_policy() -> dict[str, JsonValue]:
    """Return the complete production generation policy."""

    return {
        "do_sample": True,
        "max_new_tokens": 96,
        "min_new_tokens": 1,
        "num_beams": 1,
        "num_return_sequences": 100,
        "temperature": "0.9",
        "top_k": None,
        "top_p": "0.9",
        "use_cache": True,
    }
