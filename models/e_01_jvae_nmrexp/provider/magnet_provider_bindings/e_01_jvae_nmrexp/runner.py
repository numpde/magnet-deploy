"""Provider-side ownership of one loaded E01 runner boot."""

from __future__ import annotations

from hashlib import sha256
import socket
from typing import cast

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.attempt_identity import is_bounded_provider_attempt_key
from magnet_provider.canonical_json import JsonValue
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    MAX_SEED,
    encode_model_input,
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

    def retire_if_idle_peer_closed(self) -> bool:
        """Expose only the generic session's negative idle observation."""

        return self._session.retire_if_idle_peer_closed()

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
                "model_input": encode_model_input(client_input),
                "request_id": self._next_request_id,
                "schema_id": GENERATE_REQUEST_SCHEMA_ID,
                "seed": _seed_for(provider_attempt_key),
            }
        )
        # IDs only correlate requests within one boot; a later local framing
        # rejection may leave a harmless gap.
        self._next_request_id += 1
        outcome, response = await self._session.exchange(request)

        if outcome is RunnerTerminalOutcome.EXECUTION_FAILED:
            # The worker exits after this classified failure; never reuse it.
            self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)


def _seed_for(provider_attempt_key: str) -> int:
    if type(provider_attempt_key) is not str:
        raise TypeError("provider_attempt_key must be an exact string")
    if not is_bounded_provider_attempt_key(provider_attempt_key):
        raise ValueError(
            "provider_attempt_key must satisfy the provider attempt-key contract"
        )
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
