"""Attach scientific runners to SDK-owned child lifetimes and join retirement."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import errno
import os
import select
import socket
import stat
import time
from typing import Awaitable, Callable, Generic, TypeVar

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
    lifecycle: LifecycleSession
    owner: NativeRunnerBootOwner[_RunnerT]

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
            diagnostic = await asyncio.to_thread(_retire_lifecycle, self.lifecycle)
            self.owner._retain_retirement_diagnostic(diagnostic)
        except BaseException as error:
            failures.append(error)
        if failures:
            cause = BaseExceptionGroup("Scientific stream and native child retirement failed.", failures)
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
        self._opening_retirement = None
        self._opening_no_effect = None
        self._retirement_diagnostic: Exception | None = None
        self._preparing = False
        self._owner = SingleRunnerBootOwner[_LifecycleBoot[_RunnerT]](
            resource_key=resource_key, startup_timeout=startup_timeout,
            open_boot=self._open_runner_boot, interrupt_open=self._interrupt_opening,
        )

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

    def _interrupt_opening(self) -> None:
        session = self._opening_session
        if session is not None:
            session.request_stop()

    def _begin_opening_retirement(self):
        if self._opening_retirement is None:
            self._opening_retirement = asyncio.create_task(self._retire_opening(
                self._opening_session, self._opening_no_effect,
            ))
        return self._opening_retirement

    async def _retire_opening(self, session, startup_no_effect):
        diagnostic = await asyncio.to_thread(
            _retire_lifecycle, session, startup_no_effect=startup_no_effect,
        )
        self._retain_retirement_diagnostic(diagnostic)

    async def _settle_opening(self) -> None:
        if self._opening_session is None:
            return
        await _join_owned_cleanup(self._begin_opening_retirement())
        self._clear_opening()

    def _clear_opening(self) -> None:
        self._opening_session = None
        self._opening_retirement = None
        self._opening_no_effect = None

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

    def _open_runner_boot(self, *, startup_deadline, interrupt_fd):
        while True:
            _check_opening_interrupt(interrupt_fd)
            lock_identity = self._read_lock_identity(startup_deadline, interrupt_fd)
            session = LifecycleSession(
                self._socket_path, role=self._role, expected_lock_identity=lock_identity,
                startup_seconds=runner_lifecycle.STARTUP_SECONDS,
                retirement_seconds=runner_lifecycle.RETIREMENT_SECONDS,
            )
            self._opening_session = session
            try:
                if select.select([interrupt_fd], [], [], 0)[0]:
                    session.request_stop()
                try:
                    session.connect(deadline=startup_deadline)
                except (RunnerStartupStopped, RunnerStartupUnavailable) as stopped:
                    if type(stopped) in (RunnerStartupStopped, RunnerStartupUnavailable):
                        self._opening_no_effect = stopped
                    raise
                _check_opening_interrupt(interrupt_fd)
                connection = admit_ready_runner_stream(
                    session.science, startup_deadline=startup_deadline,
                    maximum_frame_bytes=self._maximum_frame_bytes,
                    validate_ready=self._validate_ready, interrupt_fd=interrupt_fd,
                )
                runner = self._build_runner(connection, lifecycle=session)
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
                        session.observe_retirement(
                            deadline=time.monotonic() + runner_lifecycle.RETIREMENT_SECONDS,
                        )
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
                if session.science is not None:
                    abandon_runner_socket(session.science)
                try:
                    session.request_stop()
                except BaseException as stop_error:
                    raise BaseExceptionGroup(
                        "Runner startup failed and requesting native stop also failed.",
                        (opening_error, stop_error),
                    ) from None
                if isinstance(opening_error, RunnerSessionClosed):
                    # Preserve pre-READY acquisition retry within this original
                    # budget, only after the old child and scratch have retired.
                    self._retain_retirement_diagnostic(_retire_lifecycle(session))
                    self._clear_opening()
                    continue
                raise
            self._clear_opening()
            return _LifecycleBoot(runner, session, self)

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


def _retire_lifecycle(session, *, startup_no_effect=None):
    if (type(startup_no_effect) in (RunnerStartupStopped, RunnerStartupUnavailable)
            and not session.control_connected):
        session.close()
        return
    session.retire()
    session.close()
    event = RunnerChildRetirementConfirmed(
        runner_role=session.role, operation=session.operation,
        returncode=session.retirement.returncode,
        scratch_released=session.retirement.scratch_released,
    )
    try:
        ProviderEventLogging.load().emit(event)
    except Exception as diagnostic:
        return diagnostic


async def _join_owned_cleanup(task):
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
        except Exception:
            break
    try:
        task.result()
    except BaseException as cleanup:
        failures = (cleanup,) if cancellation is None else (cancellation, cleanup)
        raise RuntimeError(
            "Cannot complete native runner cleanup; replacement remains blocked. "
            "Failure evidence: " + core_failure_diagnostic(cleanup)
        ) from BaseExceptionGroup("Runner interruption and owned retirement failure.", failures)
    if cancellation is not None:
        raise cancellation


def _check_opening_interrupt(interrupt_fd):
    if select.select([interrupt_fd], [], [], 0)[0]:
        raise InterruptedError("Native runner startup was interrupted before scientific readiness.")
