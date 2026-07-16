"""Model-neutral mechanics for one private runner request session."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
import math
import os
import socket
import stat
import struct
import time

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.owner_session_endpoint import open_owner_session_directory


class RunnerTerminalOutcome(Enum):
    """The exhaustive terminal facts a runner can report for one request.

    Success certifies one exact validated completion. Request rejection means
    model execution did not start. Execution failure means model execution or
    output handling failed. Whether either outcome permits boot reuse is a
    runner-specific lifecycle decision, not part of this vocabulary.
    Indeterminate is deliberately absent: it is the owner's local conclusion
    when no terminal response can be known, not a fact reported by the runner.
    """

    SUCCEEDED = "succeeded"
    REQUEST_REJECTED = "request_rejected"
    EXECUTION_FAILED = "execution_failed"


class RunnerSessionError(ValueError):
    """The peer or caller violated the private runner-session contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"runner session failed: {reason}")


class RunnerSessionClosed(EOFError):
    """The peer closed the stream between complete frames."""


class _RunnerSessionTruncated(RunnerSessionError):
    """A peer closed the stream after starting, but before finishing, a frame."""


class RunnerRequestIndeterminate(RuntimeError):
    """A write was attempted but no exact final runner response was obtained."""

    def __init__(self) -> None:
        super().__init__("runner request has no exact final response")


_HEADER = struct.Struct(">I")
_STARTUP_RETRY_SECONDS = 0.01


def receive_runner_document(
    connection: socket.socket,
    *,
    maximum_frame_bytes: int,
) -> JsonValue:
    """Receive one complete bounded canonical-JSON document."""

    return _receive_runner_document(
        connection,
        maximum_frame_bytes=maximum_frame_bytes,
        deadline=None,
    )


def _receive_runner_document(
    connection: socket.socket,
    *,
    maximum_frame_bytes: int,
    deadline: float | None,
) -> JsonValue:
    _require_maximum_frame_bytes(maximum_frame_bytes)
    original_timeout = connection.gettimeout()
    try:
        header = _receive_exact(
            connection,
            _HEADER.size,
            between_frames=True,
            deadline=deadline,
        )
        (body_size,) = _HEADER.unpack(header)
        if body_size == 0:
            raise RunnerSessionError("empty_frame")
        if body_size > maximum_frame_bytes:
            raise RunnerSessionError("frame_too_large")
        body = _receive_exact(
            connection,
            body_size,
            between_frames=False,
            deadline=deadline,
        )
        try:
            document = parse_canonical_json_bytes(body)
        except CanonicalJsonDecodeError:
            raise RunnerSessionError("invalid_canonical_json") from None
        if deadline is not None:
            _remaining_seconds(deadline)
        return document
    finally:
        if deadline is not None:
            connection.settimeout(original_timeout)


def send_runner_document(
    connection: socket.socket,
    document: JsonValue,
    *,
    maximum_frame_bytes: int,
) -> None:
    """Send one complete bounded canonical-JSON document."""

    connection.sendall(
        _document_frame(document, maximum_frame_bytes=maximum_frame_bytes)
    )


def open_ready_runner_session(
    socket_path: str,
    *,
    startup_deadline: float,
    maximum_frame_bytes: int,
    validate_ready: Callable[[JsonValue], None],
) -> socket.socket:
    """Attach to one private runner and require its complete readiness fact.

    The caller supplies the runner-specific readiness validator and frame cap;
    this layer owns only endpoint trust, the aggregate deadline, and cleanup.
    """

    _validate_deadline(startup_deadline)
    _require_maximum_frame_bytes(maximum_frame_bytes)
    _remaining_seconds(startup_deadline)
    parent_fd, socket_name = open_owner_session_directory(socket_path)
    try:
        while True:
            _remaining_seconds(startup_deadline)
            try:
                endpoint = os.stat(
                    socket_name,
                    dir_fd=parent_fd,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                _wait_for_startup_retry(startup_deadline)
                continue
            if not stat.S_ISSOCK(endpoint.st_mode):
                raise RuntimeError("runner endpoint is not a Unix socket")
            if (
                endpoint.st_uid != os.geteuid()
                or stat.S_IMODE(endpoint.st_mode) != 0o600
            ):
                raise PermissionError("runner endpoint is not owner-only")

            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                connection.settimeout(_remaining_seconds(startup_deadline))
                try:
                    connection.connect(socket_path)
                except (FileNotFoundError, ConnectionRefusedError):
                    # Only the bind/listen publication race is retryable. Once
                    # connected, any readiness failure ends this attachment.
                    connection.close()
                    _wait_for_startup_retry(startup_deadline)
                    continue
                validate_ready(
                    _receive_runner_document(
                        connection,
                        maximum_frame_bytes=maximum_frame_bytes,
                        deadline=startup_deadline,
                    )
                )
                _remaining_seconds(startup_deadline)
                connection.settimeout(None)
                return connection
            except BaseException:
                connection.close()
                raise
    finally:
        os.close(parent_fd)


def exchange_runner_request(
    connection: socket.socket,
    validated_request: JsonValue,
    *,
    maximum_frame_bytes: int,
    validate_response: Callable[[JsonValue, JsonValue], RunnerTerminalOutcome],
) -> tuple[RunnerTerminalOutcome, JsonValue]:
    """Send one valid request and return its runner-specific validated result.

    Runner-specific request validation is the caller's precondition; complete
    framing still finishes before the first write. After a write, transport
    loss or truncation cannot prove whether the runner acquired the request, so
    the session is closed and the request is indeterminate. A complete but
    invalid response is protocol drift: the session is still closed, while the
    validator's precise error is preserved.
    """

    if not callable(validate_response):
        raise TypeError("validate_response must be callable")
    try:
        frame = _document_frame(
            validated_request,
            maximum_frame_bytes=maximum_frame_bytes,
        )
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        raise RunnerSessionError("invalid_request_json") from None

    try:
        connection.sendall(frame)
        response = _receive_runner_document(
            connection,
            maximum_frame_bytes=maximum_frame_bytes,
            deadline=None,
        )
    except (RunnerSessionClosed, _RunnerSessionTruncated, OSError):
        connection.close()
        raise RunnerRequestIndeterminate() from None
    except BaseException:
        connection.close()
        raise

    try:
        outcome = validate_response(response, validated_request)
        if type(outcome) is not RunnerTerminalOutcome:
            raise TypeError("runner response validator returned an invalid outcome")
    except BaseException:
        # A complete response removes transport ambiguity, but any validation
        # failure still poisons the sequential stream.
        connection.close()
        raise
    return outcome, response


def _document_frame(
    document: JsonValue,
    *,
    maximum_frame_bytes: int,
) -> bytes:
    _require_maximum_frame_bytes(maximum_frame_bytes)
    body = canonical_json_bytes(document)
    if not body or len(body) > maximum_frame_bytes:
        raise RunnerSessionError("frame_too_large")
    return _HEADER.pack(len(body)) + body


def _receive_exact(
    connection: socket.socket,
    size: int,
    *,
    between_frames: bool,
    deadline: float | None,
) -> bytes:
    received = bytearray()
    while len(received) < size:
        if deadline is not None:
            connection.settimeout(_remaining_seconds(deadline))
        chunk = connection.recv(size - len(received))
        if not chunk:
            if between_frames and not received:
                raise RunnerSessionClosed("owner session closed")
            raise _RunnerSessionTruncated("truncated_frame")
        received.extend(chunk)
    return bytes(received)


def _require_maximum_frame_bytes(value: object) -> None:
    if type(value) is not int or not 1 <= value <= 2**32 - 1:
        raise ValueError("maximum_frame_bytes must fit a non-empty uint32 frame")


def _validate_deadline(deadline: object) -> None:
    try:
        valid = type(deadline) in (int, float) and math.isfinite(deadline)
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("runner startup deadline must be finite")


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("runner session deadline expired")
    return remaining


def _wait_for_startup_retry(deadline: float) -> None:
    time.sleep(min(_STARTUP_RETRY_SECONDS, _remaining_seconds(deadline)))
