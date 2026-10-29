"""Attach scientific runners to SDK-owned child lifetimes and join retirement."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import errno
from functools import partial
import os
import select
import socket
import stat
import time
from typing import Awaitable, Callable, Generic, TypeVar

from provider_core.async_runner_session import AsyncRunnerSession, await_original
from provider_core.task_boundary import contain_task_exit
from provider_core.runner import LOCK_NAME
from provider_core.runner_session import (
    RunnerSession as LifecycleSession,
    RunnerStartupStopped,
    RunnerStartupUnavailable,
)

from magnet_provider import runner_lifecycle
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.owner_session_endpoint import open_owner_session_directory
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import RunnerChildRetirementConfirmed
from magnet_provider.runner_session import (
    NativeWorkerExited, RunnerSessionClosed, _RunnerSessionTruncated,
    abandon_runner_socket, admit_ready_runner_stream,
)
from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner


_RunnerT = TypeVar("_RunnerT")
_ResultT = TypeVar("_ResultT")


@dataclass
class _LifecycleBoot(Generic[_RunnerT]):
    runner: _RunnerT
    control: AsyncRunnerSession
    owner: NativeRunnerBootOwner[_RunnerT]

    @property
    def lifecycle(self) -> LifecycleSession:
        return self.control.session

    @property
    def is_reusable(self) -> bool:
        return self.runner.is_reusable

    def observe_reusability(self) -> None:
        self.runner.observe_reusability()

    async def aclose(self) -> None:
        failures = []
        try:
            await self.runner.aclose()
        except BaseException as error:
            failures.append(error)
        try:
            diagnostic = await _retire_lifecycle(self.control)
            self.owner._retain_retirement_diagnostic(diagnostic)
        except BaseException as error:
            failures.append(error)
        if failures:
            cause = BaseExceptionGroup("Native runner cleanup retained failures.", failures)
            raise RuntimeError(
                "Cannot complete native runner cleanup; replacement remains blocked. "
                "Failure evidence: " + core_failure_diagnostic(cause)
            ) from cause


class NativeRunnerBootOwner(Generic[_RunnerT]):
    """Give the serial boot owner one scientific runner and its SDK lifetime."""

    def __init__(
        self, *, socket_path: str, role: str, resource_key: str,
        startup_timeout: float, maximum_frame_bytes: int,
        validate_ready: Callable, build_runner: Callable[..., _RunnerT],
    ) -> None:
        self._socket_path = socket_path
        self._role = role
        self._maximum_frame_bytes = maximum_frame_bytes
        self._validate_ready = validate_ready
        self._build_runner = build_runner
        self._opening_session = None
        self._opening_control = None
        self._opening_retirement = None
        self._retirement_diagnostic: Exception | None = None
        self._preparing = False
        self._owner = SingleRunnerBootOwner[_LifecycleBoot[_RunnerT]](
            resource_key=resource_key, startup_timeout=startup_timeout,
            open_boot=self._open_runner_boot, interrupt_open=self._interrupt_opening,
        )
        self._resource_key = resource_key

    @property
    def is_closed(self) -> bool:
        return self._owner.is_closed

    @property
    def retirement_diagnostic(self) -> Exception | None:
        """Return the first protected logging failure after native retire and close."""
        return self._retirement_diagnostic

    def _retain_retirement_diagnostic(self, diagnostic: Exception | None) -> None:
        if self._retirement_diagnostic is None and diagnostic is not None:
            self._retirement_diagnostic = diagnostic

    async def ensure_ready(self) -> None:
        if self._preparing:
            raise RuntimeError("Cannot attach a native runner: attachment is already in progress.")
        self._preparing = True
        try:
            await self._settle_opening()
            try:
                await self._owner.ensure_ready()
            except NativeWorkerExited as failure:
                failure.cleanup = self._begin_opening_retirement()
                raise
            except BaseException as opening_error:
                try:
                    await self._settle_opening()
                except BaseException as cleanup_error:
                    raise RuntimeError(
                        "Cannot complete native runner cleanup after failed or interrupted startup; "
                        "replacement remains blocked. Failure evidence: "
                        + core_failure_diagnostic(cleanup_error)
                    ) from BaseExceptionGroup(
                        "Runner startup interruption and native retirement failed.",
                        (opening_error, cleanup_error),
                    )
                raise
        finally:
            self._preparing = False

    async def use(self, operation: Callable[[_RunnerT], Awaitable[_ResultT]]) -> _ResultT:
        return await self._owner.use(lambda boot: operation(boot.runner))

    async def use_with_lifecycle(self, operation):
        """Lend the runner with its actual SDK lifecycle for one operation."""
        return await self._owner.use(lambda boot: operation(boot.runner, boot.lifecycle))

    async def use_replacement(self, original, operation):
        """Run only after the original child retired under this supervisor lifetime."""
        if original.retirement is None or not original.retirement.scratch_released:
            raise RuntimeError(
                "Cannot retry the model operation: the original runner has not confirmed "
                "retirement and scratch release."
            )

        async def checked(runner, replacement):
            if (original.generation is None or original.operation is None
                    or original.lock_identity is None
                    or replacement.role != original.role
                    or replacement.generation != original.generation
                    or replacement.lock_identity != original.lock_identity
                    or replacement.operation is None
                    or replacement.operation == original.operation):
                raise RuntimeError(
                    "Cannot retry the model operation: the replacement does not have "
                    "a new operation under the original supervisor lifetime."
                )
            return await operation(runner, replacement)

        return await self.use_with_lifecycle(checked)

    def _interrupt_opening(self) -> None:
        control = self._opening_control
        if control is not None:
            control.request_stop()

    def _begin_opening_retirement(self):
        if self._opening_retirement is None:
            self._opening_retirement = asyncio.create_task(contain_task_exit(
                self._retire_opening, self._opening_control,
            ))
        return self._opening_retirement

    async def _retire_opening(self, control):
        diagnostic = await _retire_lifecycle(control)
        self._retain_retirement_diagnostic(diagnostic)

    async def _settle_opening(self) -> None:
        if self._opening_session is None:
            return
        await _join_owned_cleanup(self._begin_opening_retirement())
        self._clear_opening()

    def _clear_opening(self) -> None:
        self._opening_session = None
        self._opening_control = None
        self._opening_retirement = None

    async def aclose(self) -> None:
        failures = []
        for close in (self._owner.aclose, self._settle_opening):
            try:
                await close()
            except BaseException as error:
                failures.append(error)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Native runner owners did not all retire.", failures)

    async def _open_runner_boot(self, *, startup_deadline, interrupt_fd):
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self._resource_key}-ready")
        try:
            return await self._open_with_executor(executor, startup_deadline, interrupt_fd)
        finally:
            executor.shutdown(wait=False)

    async def _open_with_executor(self, executor, startup_deadline, interrupt_fd):
        while True:
            _check_opening_interrupt(interrupt_fd)
            lock_identity = await self._opening_io(
                executor.submit(self._read_lock_identity, startup_deadline, interrupt_fd),
            )
            remaining = startup_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Cannot attach the native runner: its startup deadline has expired.")
            session = LifecycleSession(
                self._socket_path, role=self._role, expected_lock_identity=lock_identity,
                startup_seconds=runner_lifecycle.STARTUP_SECONDS,
                retirement_seconds=runner_lifecycle.RETIREMENT_SECONDS,
            )
            control = AsyncRunnerSession(session, setup_not_after=startup_deadline)
            self._opening_session = session
            self._opening_control = control
            try:
                if select.select([interrupt_fd], [], [], 0)[0]:
                    control.request_stop()
                remaining = startup_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Cannot attach the native runner: its startup deadline has expired.")
                await control.connect(wait_seconds=remaining)
                _check_opening_interrupt(interrupt_fd)
                connection = await self._opening_io(executor.submit(partial(
                        admit_ready_runner_stream, session.science, startup_deadline=startup_deadline,
                        maximum_frame_bytes=self._maximum_frame_bytes,
                        validate_ready=self._validate_ready, interrupt_fd=interrupt_fd,
                    )))
                runner = self._build_runner(connection, lifecycle=control)
            except BaseException as opening_error:
                unexpected_close = isinstance(opening_error, (RunnerSessionClosed, _RunnerSessionTruncated)) or (
                    isinstance(opening_error, OSError)
                    and opening_error.errno in (errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE)
                )
                if unexpected_close:
                    # Observe the original child before a local close or stop
                    # could become the cause of its exit. Timeout and requested
                    # interruption deliberately do not enter this path.
                    try:
                        await control.observe_retirement(wait_seconds=runner_lifecycle.observation_seconds())
                    except Exception:
                        # The SDK retains any failed original read. Retirement
                        # must still settle it; this cannot certify a crash.
                        pass
                    if session.original_exit is not None:
                        session.mark_interruption()
                        if session.science is not None:
                            abandon_runner_socket(session.science)
                        raise NativeWorkerExited(session, opening_error) from opening_error
                session.mark_interruption()
                if control.setup is not None and control.setup.done() and session.science is not None:
                    abandon_runner_socket(session.science)
                try:
                    control.request_stop()
                except BaseException as stop_error:
                    raise BaseExceptionGroup(
                        "Runner startup failed and requesting native stop also failed.",
                        (opening_error, stop_error),
                    ) from None
                if isinstance(opening_error, RunnerSessionClosed):
                    # Preserve pre-READY acquisition retry within this original
                    # budget, only after the old child and scratch have retired.
                    self._retain_retirement_diagnostic(await _retire_lifecycle(control))
                    self._clear_opening()
                    continue
                raise
            self._clear_opening()
            return _LifecycleBoot(runner, control, self)

    async def _opening_io(self, original):
        # Cancellation must wake and join the physical thread before its pipe
        # and scientific socket can be closed by their owners.
        owner = asyncio.current_task()
        cancellations = 0 if owner is None else owner.cancelling()
        try:
            return await await_original(original, deadline=None)
        except asyncio.CancelledError as cancellation:
            if original.done() and (owner is None or owner.cancelling() == cancellations):
                return original.result()
            self._owner._signal_startup_interrupt()
            while not original.done():
                try:
                    await await_original(original, deadline=None)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            try:
                original.result()
            except InterruptedError:
                pass
            except BaseException as failure:
                raise BaseExceptionGroup(
                    "Runner startup was cancelled and its original operation failed.",
                    (cancellation, failure),
                ) from None
            raise cancellation

    def _read_lock_identity(self, startup_deadline, interrupt_fd):
        parent, _name = open_owner_session_directory(self._socket_path)
        try:
            while True:
                _check_opening_interrupt(interrupt_fd)
                remaining = startup_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Cannot attach the native runner: its lifetime lock was not published before the startup deadline.")
                try:
                    descriptor = os.open(
                        LOCK_NAME, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent,
                    )
                except FileNotFoundError:
                    select.select([interrupt_fd], [], [], min(0.02, remaining))
                    continue
                try:
                    observed = os.fstat(descriptor)
                    if (not stat.S_ISREG(observed.st_mode)
                            or observed.st_uid != os.geteuid()
                            or stat.S_IMODE(observed.st_mode) != 0o600):
                        raise PermissionError("Cannot attach the native runner: its stable lifetime lock must be caller-owned with mode 0600.")
                    return observed.st_dev, observed.st_ino
                finally:
                    os.close(descriptor)
        finally:
            os.close(parent)


async def _retire_lifecycle(control):
    session = control.session
    stop_failure = control.stop_failure

    def raise_with_stop(error):
        if stop_failure is not None and stop_failure is not error:
            raise BaseExceptionGroup("Native stop and cleanup both failed.", (stop_failure, error)) from None
        raise error

    def close_session():
        try:
            session.close()
        except BaseException as error:
            raise_with_stop(error)

    if control.setup is None:
        close_session()
        if stop_failure is not None and not isinstance(stop_failure, Exception):
            raise stop_failure
        return stop_failure
    if session.retirement is None:
        try:
            control.request_stop()
        except BaseException as error:
            if stop_failure is None:
                stop_failure = error
    if control.retirement_deadline is None and stop_failure is not None:
        raise stop_failure
    remaining = control.retirement_deadline - time.monotonic()
    if remaining <= 0 and not control.setup.done():
        raise_with_stop(TimeoutError("Cannot confirm native setup stopped within its original cleanup allowance."))
    try:
        await control.connect(wait_seconds=remaining if remaining > 0 else runner_lifecycle.RETIREMENT_SECONDS)
    except BaseException as error:
        if type(error) in (RunnerStartupStopped, RunnerStartupUnavailable) and not session.control_connected:
            close_session()
            if stop_failure is not None and not isinstance(stop_failure, Exception):
                raise stop_failure
            return stop_failure
        raise_with_stop(error)
    remaining = control.retirement_deadline - time.monotonic()
    if remaining <= 0 and (control.reader is None or not control.reader.done()):
        raise_with_stop(TimeoutError("Cannot confirm native retirement within its original cleanup allowance."))
    try:
        # A completed reader can still be joined after the cap; this dispatches
        # no new read and preserves its original result.
        await control.join_retirement(
            wait_seconds=remaining if remaining > 0 else runner_lifecycle.RETIREMENT_SECONDS,
        )
    except BaseException as error:
        raise_with_stop(error)
    close_session()
    event = RunnerChildRetirementConfirmed(
        runner_role=session.role, operation=session.operation,
        returncode=session.retirement.returncode,
        scratch_released=session.retirement.scratch_released,
    )
    diagnostic = None
    try:
        ProviderEventLogging.load().emit(event)
    except Exception as error:
        diagnostic = error
    if stop_failure is not None:
        if not isinstance(stop_failure, Exception):
            if diagnostic is not None:
                raise BaseExceptionGroup("Native stop and retirement diagnostics failed.", (stop_failure, diagnostic)) from None
            raise stop_failure
        if diagnostic is not None:
            return ExceptionGroup("Native stop and retirement diagnostics failed.", (stop_failure, diagnostic))
        return stop_failure
    return diagnostic


async def _join_owned_cleanup(task):
    cancellation = None
    owner = asyncio.current_task()
    cancellations = 0 if owner is None else owner.cancelling()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            current = 0 if owner is None else owner.cancelling()
            if current > cancellations and cancellation is None:
                cancellation = error
            cancellations = current
        except (Exception, BaseExceptionGroup):
            break
    try:
        task.result()
    except BaseException as cleanup:
        failures = (cleanup,) if cancellation is None else (cancellation, cleanup)
        raise RuntimeError(
            "Cannot complete native runner cleanup; replacement remains blocked. "
            "Failure evidence: " + core_failure_diagnostic(cleanup)
        ) from BaseExceptionGroup("Native runner cleanup retained failures.", failures)
    if cancellation is not None:
        raise cancellation


def _check_opening_interrupt(interrupt_fd):
    if select.select([interrupt_fd], [], [], 0)[0]:
        raise InterruptedError("Native runner startup was interrupted before scientific readiness.")
