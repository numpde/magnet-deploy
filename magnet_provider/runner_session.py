"""Model-neutral mechanics for one private runner request session."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
import errno
import math
import os
import select
import socket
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


class RunnerTerminalOutcome(Enum):
    """The exhaustive terminal facts a runner can report for one request.

    Success certifies one exact validated completion. Request rejection means
    model execution did not start. Execution failure means model execution or
    output handling failed. Result too large means computation completed, but
    its response exceeds a transport or publication byte limit. Boot reuse is a
    runner-specific lifecycle decision, not part of this vocabulary.
    Indeterminate is deliberately absent: it is the owner's local conclusion
    when no terminal response can be known, not a fact reported by the runner.
    """

    SUCCEEDED = "succeeded"
    REQUEST_REJECTED = "request_rejected"
    EXECUTION_FAILED = "execution_failed"
    RESULT_TOO_LARGE = "result_too_large"


class RunnerSessionError(ValueError):
    """The peer or caller violated the private runner-session contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"runner session failed: {reason}")


class ScientificRetryRequiresCpu(RunnerSessionError):
    """A positive scientific retry policy cannot run on the loaded device."""

    def __init__(self) -> None:
        super().__init__("scientific retry requires a CPU runner")


class RunnerSessionClosed(EOFError):
    """The peer closed the stream between complete frames."""


class _RunnerSessionTruncated(RunnerSessionError):
    """A peer closed the stream after starting, but before finishing, a frame."""


class _UnexpectedNativeStream(Exception):
    """Carry the original stream failure to the control owner before local stop."""

    def __init__(self, cause):
        self.cause = cause


class _PostFrameValidationFailure(Exception):
    """Retain the exact validator failure across the executor boundary."""

    def __init__(self, cause):
        super().__init__("Runner response validation failed.")
        self.cause = cause


class RunnerRequestIndeterminate(RuntimeError):
    """The request may have been delivered, but has no exact final response."""

    def __init__(self, message: str = "runner request has no exact final response") -> None:
        super().__init__(message)


class RunnerExecutionFailed(RuntimeError):
    """Retain the admitted diagnostic from a known remote execution failure."""

    def __init__(self, diagnostic: str) -> None:
        self.diagnostic = diagnostic
        super().__init__("Cannot complete scientific execution: the runner reported an execution failure.")


class RunnerPriorFailure(Exception):
    """Retain a known first runner failure when later work fails."""

    def __init__(self, result):
        self.result = result
        super().__init__("The first runner operation returned a known failure before cleanup or retry.")


class NativeWorkerExited(RuntimeError):
    """Retain the original native owner and its scientific I/O failure.

    The boot owner attaches its exact cleanup task before this reaches the
    scientific session. Only that session can bind the fact to an Attempt.
    """

    def __init__(self, runner, cause):
        self.runner, self.cause = runner, cause
        self.cleanup = None
        self.endpoint_cleanup = None
        super().__init__("The native worker exited before returning a complete scientific response.")


class RunnerRetirementFailed(RuntimeError):
    """Retain the original request and the exact boot cleanup still in doubt."""

    def __init__(self, cause, cleanup):
        self.cause, self.cleanup = cause, cleanup
        super().__init__(
            "Cannot confirm runner cleanup after request handling ended; replacement remains blocked."
        )


_HEADER = struct.Struct(">I")


class RunnerSession:
    """Own one ready runner stream and its complete mechanical exchange.

    Model code supplies only the immutable frame cap and response validator.
    This owner retains framing, I/O, aggregate deadline, cancellation, and
    poisoned-stream cleanup so those guarantees cannot be bypassed by an
    injected exchange implementation. The validator must be finite,
    synchronous, dependency-light work: socket retirement cannot preempt
    arbitrary code already running in the session thread.
    """

    def __init__(
        self,
        connection: socket.socket,
        *,
        maximum_frame_bytes: int,
        validate_response: Callable[
            [JsonValue, JsonValue], RunnerTerminalOutcome
        ],
        request_timeout: float,
        lifecycle=None,
    ) -> None:
        if not isinstance(connection, socket.socket) or connection.fileno() < 0:
            raise TypeError("connection must be an open socket")
        _require_maximum_frame_bytes(maximum_frame_bytes)
        if not callable(validate_response):
            raise TypeError("validate_response must be callable")
        if (
            type(request_timeout) not in (int, float)
            or not math.isfinite(request_timeout)
            or request_timeout <= 0
        ):
            raise ValueError("request_timeout must be finite and positive")
        self._connection = connection
        self._maximum_frame_bytes = maximum_frame_bytes
        self._validate_response = validate_response
        self._request_timeout = request_timeout
        self._lifecycle = lifecycle
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="runner-session",
        )
        self._active_request: asyncio.Future[
            tuple[RunnerTerminalOutcome, JsonValue]
        ] | None = None
        self._retired = False

    @property
    def is_retired(self) -> bool:
        """Return whether this session has been permanently retired locally."""

        return self._retired

    def retire_if_idle_peer_closed(self) -> bool:
        """Retire an idle stream only when the kernel already exposes closure.

        This non-consuming observation is deliberately weaker than a liveness
        check: false means only that EOF is not currently visible. True means
        the session has already been retired. Any peer data between requests
        violates the serial protocol instead of becoming an accidental prefix
        of the next response.
        """

        if self._active_request is not None:
            raise RuntimeError("runner session has an active request")
        if self._retired:
            return True
        try:
            pending = self._connection.recv(
                1,
                socket.MSG_PEEK | socket.MSG_DONTWAIT,
            )
        except BlockingIOError:
            return False
        except OSError:
            self.retire()
            raise RunnerSessionError("idle_observation_failed") from None
        if pending:
            self.retire()
            raise RunnerSessionError("unexpected_idle_data")
        self.retire()
        return True

    async def exchange(
        self,
        request: JsonValue,
        /,
    ) -> tuple[RunnerTerminalOutcome, JsonValue]:
        if self._retired:
            raise RuntimeError("runner session is retired")
        if self._active_request is not None:
            # The first runtime admits one request and owns no hidden queue.
            # Concurrent entry is composition drift, not work to defer silently.
            raise RuntimeError("runner session already has an active request")

        # Canonicalization is a local, pre-write operation. Complete it before
        # the request deadline begins so local input failure cannot be reported
        # as uncertain delivery. The private snapshot also makes correlation
        # refer to the bytes sent, not a caller-owned mutable alias.
        frame, request_snapshot = _prepare_runner_request(
            request,
            maximum_frame_bytes=self._maximum_frame_bytes,
        )

        # A private worker keeps this operation independent of unrelated uses of
        # asyncio's default executor. The active-request guard means the executor
        # never becomes an application-level request queue.
        operation = asyncio.get_running_loop().run_in_executor(
            self._executor,
            self._exchange_with_timeout,
            frame,
            request_snapshot,
        )
        self._active_request = operation
        validation_failure = None
        try:
            # The socket timeout limits inactivity in an individual syscall. The
            # async deadline is separately necessary to bound a peer that keeps
            # making partial progress without ever completing its response.
            # asyncio.wait leaves the operation owned on timeout or cancellation;
            # task cancellation alone cannot stop a blocking syscall.
            done, _ = await asyncio.wait(
                {operation},
                timeout=self._request_timeout,
            )
            if done:
                try:
                    return operation.result()
                except _UnexpectedNativeStream as error:
                    try:
                        await self._handle_unexpected_native_stream(error.cause)
                    except BaseException:
                        self.retire()
                        raise
                except _PostFrameValidationFailure as error:
                    self.retire()
                    validation_failure = error.cause
                except BaseException:
                    self.retire()
                    raise
            else:
                validation_failure = await self._retire_and_join(operation)
                # Once the aggregate deadline expires, the owner cannot know whether
                # its complete request was acquired. Preserve that uncertainty.
                raise RunnerRequestIndeterminate(
                    "Runner response exceeded its aggregate waiting deadline; request outcome is unconfirmed."
                ) from validation_failure
        except asyncio.CancelledError as cancellation:
            try:
                validation_failure = await self._retire_and_join(operation)
            except asyncio.CancelledError as repeated:
                validation_failure = repeated.__cause__
            if validation_failure is not None and validation_failure is not cancellation:
                previous = cancellation.__cause__
                if previous is not None and previous is not validation_failure:
                    validation_failure = BaseExceptionGroup(
                        "Runner cancellation retained independent validation failure.",
                        (previous, validation_failure),
                    )
                raise cancellation from validation_failure
            raise cancellation
        finally:
            self._active_request = None
            if self._connection.fileno() < 0:
                self.retire()
        if validation_failure is not None:
            raise validation_failure

    def retire(self) -> None:
        """Make this boot permanently unusable and interrupt any active I/O."""

        if self._retired:
            return
        if self._lifecycle is not None:
            self._lifecycle.session.mark_interruption()
        self._retired = True
        try:
            self._connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            abandon_runner_socket(self._connection)
        finally:
            # _retired makes every later call a no-op, so executor ownership must
            # end here even if socket abandonment hits a programming failure.
            self._executor.shutdown(wait=False)

    async def _handle_unexpected_native_stream(self, cause):
        from magnet_provider import runner_lifecycle

        control = self._lifecycle
        observation_failure = None
        try:
            await control.observe_retirement(wait_seconds=runner_lifecycle.observation_seconds())
        except TimeoutError:
            # Wait expiry leaves the SDK's original reader active. A completed
            # reader failure is different and must remain in the evidence.
            original = control.setup if control.reader is None else control.reader
            if original is not None and original.done():
                observation_failure = original.exception()
        except (KeyboardInterrupt, SystemExit) as error:
            raise BaseExceptionGroup(
                "Scientific response and original native exit observation failed.",
                (cause, error),
            ) from None
        except Exception as error:
            observation_failure = error
        native = control.session
        self.retire()
        if native.original_exit is not None:
            raise NativeWorkerExited(native, cause) from cause
        if isinstance(observation_failure, (KeyboardInterrupt, SystemExit)):
            raise BaseExceptionGroup(
                "Scientific response and original native exit observation failed.",
                (cause, observation_failure),
            ) from None
        if observation_failure is not None and not isinstance(observation_failure, Exception):
            raise observation_failure from cause
        if isinstance(cause, RunnerSessionClosed):
            detail = "Runner connection closed before a complete response"
        elif isinstance(cause, _RunnerSessionTruncated):
            detail = "Runner response frame was truncated"
        else:
            detail = f"Runner connection failed (errno={cause.errno} {errno.errorcode[cause.errno]}: {os.strerror(cause.errno)})"
        evidence = cause if observation_failure is None else ExceptionGroup(
            "Scientific response and original native exit observation failed.",
            (cause, observation_failure),
        )
        raise RunnerRequestIndeterminate(f"{detail}; request outcome is unconfirmed.") from evidence

    async def aclose(self) -> None:
        """Retire the stream and join the operation that previously owned it."""

        operation = self._active_request
        if operation is None:
            self.retire()
            return
        await self._retire_and_join(operation)

    async def _retire_and_join(
        self,
        operation: asyncio.Future[tuple[RunnerTerminalOutcome, JsonValue]],
    ) -> BaseException | None:
        # Closing the stream interrupts the authoritative blocking codec. Join
        # it before releasing ownership so no late reader can consume data from
        # a request that its controller has already abandoned.
        self.retire()
        owner = asyncio.current_task()
        owner_cancelled = False
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            owner_cancelled = True
        owner_cancellation_count = 0 if owner is None else owner.cancelling()
        while not operation.done():
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                # A second cancellation cannot release sole ownership while
                # the thread may still be reading or validating this stream.
                if (
                    not operation.done()
                    or (
                        owner is not None
                        and owner.cancelling() > owner_cancellation_count
                    )
                ):
                    owner_cancelled = True
            except Exception:
                break
        validation_failure = None
        try:
            operation.result()
        except asyncio.CancelledError:
            pass
        except _PostFrameValidationFailure as error:
            validation_failure = error.cause
        except Exception:
            pass
        if owner_cancelled:
            raise asyncio.CancelledError() from validation_failure
        return validation_failure

    def _exchange_with_timeout(
        self,
        frame: bytes,
        request_snapshot: JsonValue,
    ) -> tuple[RunnerTerminalOutcome, JsonValue]:
        original_timeout = self._connection.gettimeout()
        self._connection.settimeout(self._request_timeout)
        try:
            return _exchange_prepared_runner_request(
                self._connection,
                frame,
                request_snapshot,
                maximum_frame_bytes=self._maximum_frame_bytes,
                validate_response=self._validate_response,
                lifecycle=self._lifecycle,
            )
        finally:
            # An exchange may close a poisoned stream itself. Cancellation sets
            # _retired before closing from the event-loop thread, avoiding a
            # racy timeout reset on a descriptor being retired concurrently.
            if not self._retired and self._connection.fileno() >= 0:
                self._connection.settimeout(original_timeout)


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
        interrupt_fd=None,
    )


def _receive_runner_document(
    connection: socket.socket,
    *,
    maximum_frame_bytes: int,
    deadline: float | None,
    interrupt_fd: int | None,
) -> JsonValue:
    _require_maximum_frame_bytes(maximum_frame_bytes)
    original_timeout = connection.gettimeout()
    try:
        header = _receive_exact(
            connection,
            _HEADER.size,
            between_frames=True,
            deadline=deadline,
            interrupt_fd=interrupt_fd,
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
            interrupt_fd=interrupt_fd,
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


def admit_ready_runner_stream(
    connection: socket.socket, *, startup_deadline: float,
    maximum_frame_bytes: int, validate_ready: Callable[[JsonValue], None],
    interrupt_fd: int | None = None,
) -> socket.socket:
    """Admit scientific readiness on an already-owned stream under one deadline.

    The caller retains the stream and closes it if admission fails. A separate
    lifecycle owner, when present, still owns child retirement confirmation.
    """
    _validate_deadline(startup_deadline)
    _require_maximum_frame_bytes(maximum_frame_bytes)
    _require_interrupt_fd(interrupt_fd)
    validate_ready(_receive_runner_document(
        connection, maximum_frame_bytes=maximum_frame_bytes,
        deadline=startup_deadline, interrupt_fd=interrupt_fd,
    ))
    _remaining_seconds(startup_deadline)
    connection.settimeout(None)
    return connection


def _exchange_prepared_runner_request(
    connection: socket.socket,
    frame: bytes,
    request_snapshot: JsonValue,
    *,
    maximum_frame_bytes: int,
    validate_response: Callable[[JsonValue, JsonValue], RunnerTerminalOutcome],
    lifecycle=None,
) -> tuple[RunnerTerminalOutcome, JsonValue]:

    try:
        connection.sendall(frame)
        response = _receive_runner_document(
            connection,
            maximum_frame_bytes=maximum_frame_bytes,
            deadline=None,
            interrupt_fd=None,
        )
    except (RunnerSessionClosed, _RunnerSessionTruncated, OSError) as error:
        if lifecycle is not None:
            unexpected_close = isinstance(error, (RunnerSessionClosed, _RunnerSessionTruncated)) or (
                isinstance(error, OSError) and error.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE)
            )
            if unexpected_close:
                # Hand the original EOF to the async control owner before any
                # deliberate close can obscure whether the worker exited first.
                raise _UnexpectedNativeStream(error) from error
            lifecycle.session.mark_interruption()
        abandon_runner_socket(connection)
        if isinstance(error, RunnerSessionClosed):
            detail = "Runner connection closed before a complete response"
        elif isinstance(error, _RunnerSessionTruncated):
            detail = "Runner response frame was truncated"
        elif isinstance(error, TimeoutError):
            detail = "Runner socket I/O timed out"
        elif type(error.errno) is int and error.errno in errno.errorcode:
            detail = f"Runner connection failed (errno={error.errno} {errno.errorcode[error.errno]}: {os.strerror(error.errno)})"
        else:
            detail = "Runner connection failed"
        raise RunnerRequestIndeterminate(f"{detail}; request outcome is unconfirmed.") from error
    except BaseException:
        if lifecycle is not None:
            lifecycle.session.mark_interruption()
        abandon_runner_socket(connection)
        raise

    try:
        outcome = validate_response(response, request_snapshot)
        if type(outcome) is not RunnerTerminalOutcome:
            raise TypeError("runner response validator returned an invalid outcome")
    except BaseException as error:
        # A complete response removes transport ambiguity, but any validation
        # failure still poisons the sequential stream.
        if lifecycle is not None:
            lifecycle.session.mark_interruption()
        abandon_runner_socket(connection)
        raise _PostFrameValidationFailure(error) from None
    return outcome, response


def abandon_runner_socket(connection: socket.socket) -> None:
    """Relinquish an unusable socket without replacing its operation's outcome.

    Python has already made the socket unusable when OS-level close reports an
    error, leaving no further resource action for the caller to take.
    """

    try:
        connection.close()
    except OSError:
        pass


def _prepare_runner_request(
    request: JsonValue,
    *,
    maximum_frame_bytes: int,
) -> tuple[bytes, JsonValue]:
    try:
        frame = _document_frame(
            request,
            maximum_frame_bytes=maximum_frame_bytes,
        )
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        raise RunnerSessionError("invalid_request_json") from None
    # Parsing our canonical bytes creates the private value later used by the
    # response validator. This is intentionally not a caller-owned deep copy.
    snapshot = parse_canonical_json_bytes(frame[_HEADER.size :])
    return frame, snapshot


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
    interrupt_fd: int | None,
) -> bytes:
    received = bytearray()
    while len(received) < size:
        if deadline is not None:
            if interrupt_fd is not None:
                readable, _, _ = select.select(
                    [connection, interrupt_fd],
                    [],
                    [],
                    _remaining_seconds(deadline),
                )
                if interrupt_fd in readable:
                    raise InterruptedError("runner session opening interrupted")
                if not readable:
                    raise TimeoutError("timed out")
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


def _require_interrupt_fd(interrupt_fd: object) -> None:
    if interrupt_fd is not None and (
        type(interrupt_fd) is not int or interrupt_fd < 0
    ):
        raise ValueError(
            "runner startup interrupt fd must be a non-negative integer"
        )


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("runner session deadline expired")
    return remaining
