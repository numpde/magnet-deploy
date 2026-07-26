"""Own the provider's attachment to one ready E01 model boot.

The owner coordinates startup, generation, and close around the blocking UDS
connector. Process replacement remains outside one ``generate`` call: a lost
or failed boot is retired rather than silently replaced beneath that request.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import math
import os
import socket
import time
from typing import TypeVar

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider_bindings.e_01_jvae_nmrexp.runner import E01Runner
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_session import (
    open_ready_runner_session,
)
from magnet_provider.runner_session import (
    RunnerSessionClosed,
    RunnerTerminalOutcome,
    abandon_runner_socket,
)


_T = TypeVar("_T")


class E01RunnerBootOwner:
    """Attach, use, and retire one ready E01 boot at a time."""

    # DESIGN-SMELL: Attachment, cancellation, serialized use, replacement, and
    # close below do not depend on E01, but concrete E01 construction and
    # generate arguments keep this per-runner lifecycle from being reused by
    # another runner implementation. The reusable ownership boundary and model
    # binding are currently fused.
    def __init__(
        self,
        *,
        socket_path: str,
        startup_timeout: float,
        request_timeout: float,
    ) -> None:
        if type(socket_path) is not str or not socket_path:
            raise TypeError("socket_path must be non-empty text")
        self._startup_timeout = _positive_timeout(
            startup_timeout,
            name="startup_timeout",
        )
        self._request_timeout = _positive_timeout(
            request_timeout,
            name="request_timeout",
        )
        self._socket_path = socket_path
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="e01-runner-startup",
        )
        self._runner: E01Runner | None = None
        self._opening = False
        self._opening_done: asyncio.Event | None = None
        self._interrupt_write_fd: int | None = None
        self._active = False
        self._active_done: asyncio.Event | None = None
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def ensure_ready(self) -> None:
        """Ensure one loaded boot is attached and reusable."""

        if self._closed:
            raise RuntimeError("E01 runner boot owner is closed")
        if self._opening:
            raise RuntimeError("E01 runner attachment is already in progress")
        if self._active:
            raise RuntimeError("E01 runner generation is active")
        runner = self._runner
        if runner is not None:
            if not runner.retire_if_idle_peer_closed():
                return
            # The session has already retired the observably closed stream.
            # Clear the attachment and use the bounded replacement path.
            if self._runner is runner:
                self._runner = None

        opening_done = asyncio.Event()
        # Acquire the wakeup channel before publishing an opening operation.
        # Otherwise descriptor exhaustion would leave close waiting on an
        # operation that never entered the cleanup block below.
        interrupt_read, interrupt_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        self._opening = True
        self._opening_done = opening_done
        self._interrupt_write_fd = interrupt_write
        connection: socket.socket | None = None
        try:
            deadline = time.monotonic() + self._startup_timeout
            while True:
                operation = asyncio.get_running_loop().run_in_executor(
                    self._executor,
                    partial(
                        open_ready_runner_session,
                        self._socket_path,
                        startup_deadline=deadline,
                        interrupt_fd=interrupt_read,
                    ),
                )
                try:
                    connection = await asyncio.shield(operation)
                    break
                except RunnerSessionClosed:
                    # A peer that disappears before readiness has not acquired
                    # provider work. Compose may publish its replacement within
                    # the same aggregate cold-start allowance.
                    continue
                except asyncio.CancelledError:
                    self._signal_startup_interrupt()
                    await _join_future(operation)
                    if not operation.cancelled() and operation.exception() is None:
                        abandon_runner_socket(operation.result())
                    raise

            if self._closed:
                abandon_runner_socket(connection)
                raise RuntimeError("E01 runner boot owner is closed")
            try:
                self._runner = E01Runner(
                    connection,
                    request_timeout=self._request_timeout,
                )
            except BaseException:
                abandon_runner_socket(connection)
                raise
        except InterruptedError:
            if self._closed:
                raise RuntimeError("E01 runner boot owner is closed") from None
            raise
        finally:
            self._interrupt_write_fd = None
            try:
                os.close(interrupt_read)
            finally:
                try:
                    os.close(interrupt_write)
                finally:
                    # A close defect may escape, but it cannot leave aclose
                    # waiting on startup work that has already stopped.
                    self._opening = False
                    opening_done.set()

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        """Run one request on the attached boot without lazy replacement.

        Success and request rejection preserve the boot. Execution failure or
        an exception retires it so only a later explicit readiness check may
        attach a replacement.
        """

        if self._closed:
            raise RuntimeError("E01 runner boot owner is closed")
        if self._opening:
            raise RuntimeError("E01 runner attachment is in progress")
        if self._active:
            raise RuntimeError("E01 runner generation is already active")
        runner = self._runner
        if runner is None:
            raise RuntimeError("E01 runner boot is not ready")

        active_done = asyncio.Event()
        self._active = True
        self._active_done = active_done
        retire = False
        try:
            outcome, response = await runner.generate(
                client_input=client_input,
                provider_attempt_key=provider_attempt_key,
            )
            # DESIGN-SMELL: E01Runner.generate maps this outcome to session
            # retirement, while this owner independently maps it to boot
            # retirement. Repeating that reuse-policy decision can diverge.
            retire = outcome is RunnerTerminalOutcome.EXECUTION_FAILED
            return outcome, response
        except BaseException:
            retire = True
            raise
        finally:
            try:
                if retire or self._closed:
                    try:
                        await runner.aclose()
                    finally:
                        # A boot selected for retirement is never reusable,
                        # including when cleanup exposes an implementation defect.
                        if self._runner is runner:
                            self._runner = None
            finally:
                # Cleanup must not strand close behind stale coordination state,
                # even if an unexpected runner implementation defect escapes.
                self._active = False
                active_done.set()

    async def aclose(self) -> None:
        """Return only after startup, request, and cleanup handoffs terminate."""

        if self._close_task is None:
            self._closed = True
            self._signal_startup_interrupt()
            self._close_task = asyncio.create_task(self._close())
        cancelled = await _join_future(self._close_task)
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError()

    async def _close(self) -> None:
        """Join startup and active generation before releasing connector state."""

        opening_done = self._opening_done
        if self._opening and opening_done is not None:
            await opening_done.wait()

        try:
            try:
                runner = self._runner
                if runner is not None:
                    await runner.aclose()
            finally:
                # Runner cleanup may expose a defect, but the active request
                # remains owned until its generate task publishes completion.
                active_done = self._active_done
                if self._active and active_done is not None:
                    await active_done.wait()
                self._runner = None
        finally:
            # Every submitted connector has completed before this point, so this
            # is a non-blocking ownership assertion rather than event-loop work.
            self._executor.shutdown(wait=True)

    def _signal_startup_interrupt(self) -> None:
        interrupt_write = self._interrupt_write_fd
        if interrupt_write is None:
            return
        try:
            os.write(interrupt_write, b"\0")
        except (BlockingIOError, OSError):
            # The pipe is a level-triggered wakeup. A full or concurrently
            # closing pipe already establishes the only fact the reader needs.
            pass


async def _join_future(future: asyncio.Future[_T]) -> bool:
    """Join sole-owned work despite repeated cancellation.

    Return whether the current task was cancelled so its caller can re-raise
    only after the resource owner has reached a terminal state.
    """

    cancelled = False
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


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
