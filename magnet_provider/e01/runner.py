"""Provider-side ownership of one loaded E01 runner boot."""

from __future__ import annotations

from hashlib import sha256
import socket
from typing import cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    MAX_SEED,
    project_model_input,
    validate_generate_request,
    validate_generate_response,
)
from magnet_provider.runner_session import RunnerSession, RunnerTerminalOutcome


class E01Runner:
    """Project typed E01 input through one serial, ready model boot."""

    def __init__(
        self,
        connection: socket.socket,
        *,
        request_timeout: float,
    ) -> None:
        self._session = RunnerSession(
            connection,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_response=validate_generate_response,
            request_timeout=request_timeout,
        )
        self._next_request_id = 1

    async def aclose(self) -> None:
        """Retire this runner boot and join its active blocking exchange."""

        await self._session.aclose()

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        if type(client_input) is not Client1HNmrInput:
            raise TypeError("client_input must be a Client1HNmrInput")
        if self._next_request_id > MAX_REQUEST_ID:
            raise RuntimeError("E01 runner request ids are exhausted")

        request = validate_generate_request(
            {
                "decode": _decode_policy(),
                "model_input": cast(
                    dict[str, JsonValue],
                    project_model_input(client_input.as_json_dict()),
                ),
                "request_id": self._next_request_id,
                "schema_id": GENERATE_REQUEST_SCHEMA_ID,
                "seed": _seed_for(provider_attempt_key),
            }
        )
        # Consume an id only after the complete command passes local validation.
        # Correlation values need uniqueness within this boot, not contiguity.
        self._next_request_id += 1
        outcome, response = await self._session.exchange(request)

        match outcome:
            case RunnerTerminalOutcome.SUCCEEDED:
                pass
            case RunnerTerminalOutcome.REQUEST_REJECTED:
                # E01 rejects before model execution and explicitly keeps this
                # loaded boot reusable for the next serial request.
                pass
            case RunnerTerminalOutcome.EXECUTION_FAILED:
                # The worker sends this terminal response and exits; retiring the
                # owner side prevents a race with that process shutdown.
                self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)


def _seed_for(provider_attempt_key: str) -> int:
    if type(provider_attempt_key) is not str or not provider_attempt_key:
        raise TypeError("provider_attempt_key must be non-empty text")
    digest = sha256(
        b"magnet.e01.seed.v1\0" + provider_attempt_key.encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") & MAX_SEED


def _decode_policy() -> dict[str, JsonValue]:
    # These settings are part of this E01 inference capability, not choices a
    # generic processor or caller may vary independently of the loaded model.
    return {
        "do_sample": True,
        "max_new_tokens": 96,
        "min_new_tokens": 1,
        "num_beams": 1,
        "num_return_sequences": 10,
        "temperature": "0.9",
        "top_k": None,
        "top_p": "0.95",
        "use_cache": True,
    }
