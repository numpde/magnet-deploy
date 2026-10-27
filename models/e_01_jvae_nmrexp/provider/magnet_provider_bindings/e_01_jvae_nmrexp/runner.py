"""Provider-side ownership of one loaded E01 runner boot."""

from __future__ import annotations

from hashlib import sha256
import socket
from typing import cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import JsonValue
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    MAX_SEED,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    encode_model_input,
    validate_runner_response,
)
from magnet_provider.runner_session import RunnerSession, RunnerTerminalOutcome


class E01Runner:
    """Project typed E01 input through one serial, ready model boot."""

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
        """Return whether this boot remains eligible for another request."""

        return (
            not self._session.is_retired
            and self._next_request_id <= MAX_REQUEST_ID
        )

    async def aclose(self) -> None:
        """Retire this runner boot and join its active blocking exchange."""

        await self._session.aclose()

    def observe_reusability(self) -> None:
        """Retire the boot if the idle session exposes peer closure."""

        self._session.retire_if_idle_peer_closed()

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
        result_context: dict[str, JsonValue],
        maximum_result_bytes: int,
        verbosity: ResultVerbosity,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        request_id = self._take_request_id()

        request: dict[str, JsonValue] = {
            "decode": _decode_policy(),
            "model_input": encode_model_input(client_input),
            "request_id": request_id,
            "result_context": result_context,
            "maximum_result_bytes": maximum_result_bytes,
            "verbosity": verbosity.value,
            "schema_id": GENERATE_REQUEST_SCHEMA_ID,
            "seed": _seed_for(provider_attempt_key),
        }
        # IDs only correlate requests within one boot; a later local framing
        # rejection may leave a harmless gap.
        outcome, response = await self._session.exchange(request)

        if outcome is RunnerTerminalOutcome.EXECUTION_FAILED:
            # The worker exits after this classified failure; never reuse it.
            self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        request: dict[str, JsonValue] = {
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
        b"magnet.e01.seed.v1\0" + provider_attempt_key.encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") & MAX_SEED


def _decode_policy() -> dict[str, JsonValue]:
    """Return the complete production generation policy."""

    # These settings are part of this E01 implementation, not choices a
    # generic processor or caller may vary independently of the loaded model.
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
