"""Bounded canonical-JSON framing for the private E01 runner stream."""

from __future__ import annotations

import socket
import struct

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


READY_SCHEMA_ID = "magnet.e01.runner.ready.v1"
GENERATE_REQUEST_SCHEMA_ID = "magnet.e01.runner.generate.request.v1"
GENERATE_RESPONSE_SCHEMA_ID = "magnet.e01.runner.generate.response.v1"

# This is an allocation-safety capability, not semantic acceptance policy.
# A release may select a smaller exact limit, never a larger one.
MAX_FRAME_BYTES = 262_144
_HEADER = struct.Struct(">I")


class RunnerSessionError(ValueError):
    """The peer violated the private E01 stream contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"E01 runner session failed: {reason}")


class RunnerSessionClosed(EOFError):
    """The owning peer closed the stream between complete frames."""


def receive_document(connection: socket.socket) -> JsonValue:
    """Receive one complete bounded canonical-JSON document."""

    header = _receive_exact(connection, _HEADER.size, between_frames=True)
    (body_size,) = _HEADER.unpack(header)
    if body_size == 0:
        raise RunnerSessionError("empty_frame")
    if body_size > MAX_FRAME_BYTES:
        raise RunnerSessionError("frame_too_large")
    body = _receive_exact(connection, body_size, between_frames=False)
    try:
        return parse_canonical_json_bytes(body)
    except CanonicalJsonDecodeError:
        raise RunnerSessionError("invalid_canonical_json") from None


def send_document(connection: socket.socket, document: JsonValue) -> None:
    """Send one complete bounded canonical-JSON document."""

    body = canonical_json_bytes(document)
    if not body or len(body) > MAX_FRAME_BYTES:
        raise RunnerSessionError("frame_too_large")
    connection.sendall(_HEADER.pack(len(body)) + body)


def _receive_exact(
    connection: socket.socket,
    size: int,
    *,
    between_frames: bool,
) -> bytes:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = connection.recv(size - received)
        if not chunk:
            if between_frames and received == 0:
                raise RunnerSessionClosed("owner session closed")
            raise RunnerSessionError("truncated_frame")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)
