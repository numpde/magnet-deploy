"""Own ordered teardown and bounded evidence for provider resources."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import signal

from provider_core.api import ProviderAPI
from provider_core.task_boundary import contain_task_exit

import magnet_provider.provider_events as _events
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane_service import AnalysisLaneService
from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.diagnostic_text import core_failure_diagnostic


CleanupFailureKey = tuple[str | None, str | None, str]


def report_cleanup_failure(
    failures: dict[CleanupFailureKey, BaseException],
    *,
    cause: BaseException,
    diagnostics: dict[CleanupFailureKey, Exception],
    event_logging: ProviderEventLogging,
    operation: str,
    reason: str | None = None,
    identity: AnalysisImplementationIdentity | None = None,
    resource_name: str | None = None,
) -> None:
    """Record each failure before best-effort cleanup-event publication."""

    owner_key = None if identity is None else identity.implementation_ref
    failure_key = (owner_key, resource_name, operation)
    if failure_key in failures:
        return
    failures[failure_key] = cause
    try:
        event_logging.emit(
            _events.CleanupFailed(
                operation=operation,
                reason=reason,
                implementation_ref=(
                    None
                    if identity is None or resource_name is None
                    else identity.implementation_ref
                ),
                analysis_kind_ref=(
                    None
                    if identity is None or resource_name is None
                    else identity.analysis_kind_ref
                ),
                resource_name=(None if identity is None else resource_name),
            )
        )
    except Exception as error:
        diagnostics.setdefault((owner_key, resource_name, operation + "_event"), error)


async def join_cleanup_task(task: asyncio.Task[object]) -> None:
    """Join owned cleanup before re-raising caller cancellation once."""

    owner = asyncio.current_task()
    if owner is None:
        raise RuntimeError("cleanup join requires an owning task")
    cancellation = await _wait_for_cleanup_exit(task, owner)
    try:
        task.result()
    except BaseException as cleanup:
        if cancellation is None:
            raise
        previous = cancellation.__cause__
        if previous is not None and previous is not cleanup:
            cleanup = BaseExceptionGroup(
                "Provider cancellation retained independent cleanup failures.",
                (previous, cleanup),
            )
        raise cancellation from cleanup
    if cancellation is not None:
        raise cancellation


async def close_server_and_services(
    lane_resources: tuple[tuple[AnalysisLaneService, ProviderAPI], ...],
    *,
    event_logging: ProviderEventLogging,
    failures: dict[CleanupFailureKey, BaseException],
    diagnostics: dict[CleanupFailureKey, Exception],
    interrupt_runtime: bool = False,
    hello_api: ProviderAPI | None,
) -> tuple[BaseException, ...]:
    """Retire intake and Hello, then join every runtime and return resource errors."""

    resource_failures: list[BaseException] = []
    if hello_api is not None:
        try:
            await contain_task_exit(hello_api.retire, owner=hello_api)
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
            key = (None, None, "hello_api_retire")
            if key not in failures:
                failures[key] = error
                try:
                    event_logging.emit(_events.ProviderHelloFailed(detail=core_failure_diagnostic(error)))
                except Exception as diagnostic:
                    diagnostics.setdefault((None, None, "hello_api_retire_event"), diagnostic)
            resource_failures.append(error)
    for service, api in lane_resources:
        try:
            await contain_task_exit(api.retire, owner=api)
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
            identity = service.identity
            key = (identity.implementation_ref, "intake_api", "intake_api_retire")
            if key not in failures:
                failures[key] = error
                try:
                    event_logging.emit(_events.CleanupFailed(
                        operation="intake_api_retire", reason=core_failure_diagnostic(error),
                        implementation_ref=identity.implementation_ref,
                        analysis_kind_ref=identity.analysis_kind_ref, resource_name="intake_api",
                    ))
                except Exception as diagnostic:
                    diagnostics.setdefault((identity.implementation_ref, "intake_api", "intake_api_retire_event"), diagnostic)
            resource_failures.append(error)
    try:
        runtime_failures = await _close_analysis_runtimes(
            tuple(service for service, _api in lane_resources),
            event_logging=event_logging,
            failures=failures,
            diagnostics=diagnostics,
            interrupt_runtime=interrupt_runtime,
        )
    except asyncio.CancelledError as cancellation:
        resource_failures.append(cancellation)
    except BaseExceptionGroup as error:
        resource_failures.append(error)
    else:
        resource_failures.extend(runtime_failures)
    cancellation = next((error for error in resource_failures if isinstance(error, asyncio.CancelledError)), None)
    if cancellation is not None:
        independent = tuple(error for error in resource_failures if error is not cancellation)
        if independent and cancellation.__cause__ is None:
            raise cancellation from BaseExceptionGroup(
                "Provider resource cleanup was cancelled with independent cleanup failures.",
                independent,
            )
        raise cancellation
    return tuple(resource_failures)


async def _attempt_runtime_cleanup(
    identity: AnalysisImplementationIdentity,
    cleanup: Callable[[], Awaitable[None]],
    *,
    event_logging: ProviderEventLogging,
    failures: dict[CleanupFailureKey, BaseException],
    diagnostics: dict[CleanupFailureKey, Exception],
) -> BaseException | None:
    try:
        await contain_task_exit(cleanup)
    except AnalysisRuntimeCleanupError as error:
        for operation in error.operations:
            report_cleanup_failure(
                failures,
                cause=error,
                diagnostics=diagnostics,
                event_logging=event_logging,
                operation=operation,
                identity=identity,
                resource_name="runtime",
            )
        return error
    except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
        report_cleanup_failure(
            failures,
            cause=error,
            diagnostics=diagnostics,
            event_logging=event_logging,
            operation="analysis_runtime_close",
            identity=identity,
            resource_name="runtime",
        )
        if isinstance(error, asyncio.CancelledError):
            raise
        return error
    return None


async def _wait_for_cleanup_exit(
    task: asyncio.Task[object], owner: asyncio.Task[object]
) -> asyncio.CancelledError | None:
    """Shield cleanup while retaining the caller's first cancellation.

    Re-raising that delivery, rather than scheduling another cancellation,
    lets a caller deliberately catch it without receiving a duplicate later.
    """

    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if not owner.cancelling():
                break
            if cancellation is None:
                cancellation = error
        except (Exception, BaseExceptionGroup):
            break
    return cancellation


async def _close_analysis_runtimes(
    services: tuple[AnalysisLaneService, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: dict[CleanupFailureKey, BaseException],
    diagnostics: dict[CleanupFailureKey, Exception],
    interrupt_runtime: bool,
) -> tuple[BaseException, ...]:
    """Start every child cleanup before waiting for any one child to finish."""

    pending: list[asyncio.Task[BaseException | None]] = []
    async with asyncio.TaskGroup() as tasks:
        for service in services:
            pending.append(tasks.create_task(
                _attempt_runtime_cleanup(
                    service.identity,
                    (
                        service.interrupt
                        if interrupt_runtime
                        else service.aclose
                    ),
                    event_logging=event_logging,
                    failures=failures,
                    diagnostics=diagnostics,
                ),
                name=(
                    "provider-runtime-cleanup:"
                    f"{service.identity.implementation_ref}"
                ),
            ))
    resource_failures: list[BaseException] = []
    cancellation: asyncio.CancelledError | None = None
    for task in pending:
        try:
            failure = task.result()
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
            elif error is not cancellation:
                resource_failures.append(error)
        else:
            if failure is not None:
                resource_failures.append(failure)
    if cancellation is not None:
        if resource_failures and cancellation.__cause__ is None:
            raise cancellation from BaseExceptionGroup(
                "Provider runtime cleanup was cancelled alongside independent runtime cleanup failures.",
                resource_failures,
            )
        raise cancellation
    return tuple(resource_failures)


def remove_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    handlers: tuple[signal.Signals, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: dict[CleanupFailureKey, BaseException],
    diagnostics: dict[CleanupFailureKey, Exception],
) -> None:
    """Remove handlers after the process owner confirms resource settlement."""
    for handled_signal in reversed(handlers):
        try:
            loop.remove_signal_handler(handled_signal)
        except Exception as error:
            report_cleanup_failure(
                failures,
                cause=error,
                diagnostics=diagnostics,
                event_logging=event_logging,
                operation="signal_handler_remove",
            )
