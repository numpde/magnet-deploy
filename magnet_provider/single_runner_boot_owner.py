"""Own attachment, serial use, and close for one replaceable runner boot."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import math
import os
import time
from typing import Generic, Protocol, TypeVar


_T = TypeVar("_T")
_BootT = TypeVar("_BootT", bound="SingleRunnerBoot")
_BootT_co = TypeVar("_BootT_co", bound="SingleRunnerBoot", covariant=True)


class SingleRunnerBoot(Protocol):
    """The lifecycle facts required by the generic single-boot owner.

    Observation may only make reuse ineligible; it does not certify liveness.
    Close must be idempotent, interrupt active work, and join that work.
    """

    @property
    def is_reusable(self) -> bool: ...

    def observe_reusability(self) -> None: ...

    async def aclose(self) -> None: ...


class OpenBoot(Protocol[_BootT_co]):
    """Construct one ready boot within the supplied startup authority.

    Raising retains ownership of every partial resource. Returning transfers
    sole ownership of the ready boot to ``SingleRunnerBootOwner``.
    """

    def __call__(
        self,
        *,
        startup_deadline: float,
        interrupt_fd: int,
    ) -> _BootT_co: ...


class SingleRunnerBootOwner(Generic[_BootT]):
    """Attach, use, and retire one ready runner boot at a time.

    ``resource_key`` is diagnostic context only; it does not select a runner.
    """

    def __init__(
        self,
        *,
        resource_key: str,
        startup_timeout: float,
        open_boot: OpenBoot[_BootT],
    ) -> None:
        if type(resource_key) is not str or not resource_key:
            raise TypeError("resource_key must be non-empty text")
        if not callable(open_boot):
            raise TypeError("open_boot must be callable")
        self._resource_key = resource_key
        self._startup_timeout = _positive_timeout(
            startup_timeout,
            name="startup_timeout",
        )
        self._open_boot = open_boot
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"{resource_key}-startup",
        )
        self._boot: _BootT | None = None
        self._opening = False
        self._opening_done: asyncio.Event | None = None
        self._interrupt_write_fd: int | None = None
        self._active = False
        self._active_done: asyncio.Event | None = None
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None
        self._closing_boot: _BootT | None = None
        self._boot_close_task: asyncio.Task[None] | None = None

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def ensure_ready(self) -> None:
        """Ensure one loaded boot is attached and reusable."""

        if self._closed:
            raise RuntimeError(f"{self._resource_key} boot owner is closed")
        if self._opening:
            raise RuntimeError(
                f"{self._resource_key} attachment is already in progress"
            )
        if self._active:
            raise RuntimeError(f"{self._resource_key} operation is active")
        boot = self._boot
        if boot is not None:
            try:
                if _is_reusable(boot):
                    boot.observe_reusability()
                if _is_reusable(boot):
                    return
            except BaseException:
                await self._detach(boot)
                raise
            await self._detach(boot)

        await self._open()

    async def _open(self) -> None:
        self._forget_closed_boot()
        opening_done = asyncio.Event()
        # Acquire the wakeup channel before publishing an opening operation.
        # Otherwise descriptor exhaustion would leave close waiting on an
        # operation that never entered the cleanup block below.
        interrupt_read, interrupt_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        self._opening = True
        self._opening_done = opening_done
        self._interrupt_write_fd = interrupt_write
        try:
            deadline = time.monotonic() + self._startup_timeout
            operation = asyncio.get_running_loop().run_in_executor(
                self._executor,
                partial(
                    self._open_boot,
                    startup_deadline=deadline,
                    interrupt_fd=interrupt_read,
                ),
            )
            boot = await self._await_open(operation)
            if self._closed:
                await self._detach(boot)
                raise RuntimeError(f"{self._resource_key} boot owner is closed")
            try:
                reusable = _is_reusable(boot)
            except BaseException:
                await self._detach(boot)
                raise
            if not reusable:
                await self._detach(boot)
                raise RuntimeError(
                    f"{self._resource_key} opener returned an unusable boot"
                )
            self._boot = boot
        except InterruptedError:
            if self._closed:
                raise RuntimeError(
                    f"{self._resource_key} boot owner is closed"
                ) from None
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

    async def _await_open(self, operation: asyncio.Future[_BootT]) -> _BootT:
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            self._signal_startup_interrupt()
            await _join_future(operation)
            if not operation.cancelled() and operation.exception() is None:
                await self._detach(operation.result())
            raise

    async def use(
        self,
        operation: Callable[[_BootT], Awaitable[_T]],
        /,
    ) -> _T:
        """Lend the boot for one operation without queueing or replacement.

        The callback must not retain the boot or return while child work still
        uses it. An exception retires the boot; only a normal result may retain
        a boot that still reports itself reusable.
        """

        if not callable(operation):
            raise TypeError("operation must be callable")
        if self._closed:
            raise RuntimeError(f"{self._resource_key} boot owner is closed")
        if self._opening:
            raise RuntimeError(f"{self._resource_key} attachment is in progress")
        if self._active:
            raise RuntimeError(f"{self._resource_key} operation is already active")
        boot = self._boot
        if boot is None:
            raise RuntimeError(f"{self._resource_key} boot is not ready")
        try:
            reusable = _is_reusable(boot)
        except BaseException:
            await self._detach(boot)
            raise
        if not reusable:
            await self._detach(boot)
            raise RuntimeError(f"{self._resource_key} boot is not ready")

        active_done = asyncio.Event()
        self._active = True
        self._active_done = active_done
        try:
            try:
                result = await operation(boot)
                reusable = _is_reusable(boot)
            except BaseException:
                owner = asyncio.current_task()
                initial_owner_cancellations = (
                    0 if owner is None else owner.cancelling()
                )
                try:
                    await self._detach(boot)
                except asyncio.CancelledError:
                    if owner is not None and (
                        owner.cancelling() > initial_owner_cancellations
                    ):
                        raise
                    # A cancelled close task remains visible to aclose.
                except BaseException:
                    # A failed close task remains visible to aclose; it must
                    # not replace this operation's established failure.
                    pass
                raise
            if not reusable or self._closed:
                await self._detach(boot)
            return result
        finally:
            self._active = False
            active_done.set()

    async def _detach(self, boot: _BootT) -> None:
        if self._boot is boot:
            self._boot = None
        close_task = self._boot_close_task
        if close_task is None:
            self._closing_boot = boot
            close_task = asyncio.create_task(boot.aclose())
            self._boot_close_task = close_task
        elif self._closing_boot is not boot:
            raise RuntimeError("another runner boot is already closing")
        cancelled = await _join_future(close_task)
        if cancelled:
            raise asyncio.CancelledError()
        close_task.result()

    def _forget_closed_boot(self) -> None:
        close_task = self._boot_close_task
        if close_task is None:
            return
        if not close_task.done():
            raise RuntimeError("runner boot close has not finished")
        close_task.result()
        self._boot_close_task = None
        self._closing_boot = None

    async def aclose(self) -> None:
        """Return only after startup, request, and cleanup handoffs terminate."""

        if self._close_task is None:
            self._closed = True
            self._signal_startup_interrupt()
            self._close_task = asyncio.create_task(self._close())
        cancelled = await _join_future(self._close_task)
        if cancelled:
            raise asyncio.CancelledError()
        self._close_task.result()

    async def _close(self) -> None:
        """Join startup and active use before releasing connector state."""

        opening_done = self._opening_done
        if self._opening and opening_done is not None:
            await opening_done.wait()

        try:
            try:
                boot = self._boot or self._closing_boot
                if boot is not None:
                    await self._detach(boot)
            finally:
                # Runner cleanup may expose a defect, but the active request
                # remains owned until its generate task publishes completion.
                active_done = self._active_done
                if self._active and active_done is not None:
                    await active_done.wait()
                self._boot = None
        finally:
            # Every submitted connector has completed before this point, so this
            # is a non-blocking ownership assertion rather than event-loop work.
            try:
                self._forget_closed_boot()
            finally:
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


def _is_reusable(boot: SingleRunnerBoot) -> bool:
    reusable = boot.is_reusable
    if type(reusable) is not bool:
        raise TypeError("runner boot is_reusable must be an exact boolean")
    return reusable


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
