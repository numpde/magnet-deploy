"""Own ordered teardown and bounded evidence for provider resources."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import signal

import httpx
from provider_core.api import ProviderAPI

import magnet_provider.provider_events as _events
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane_service import AnalysisLaneService
from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.terminal_handoff import TerminalHandoff
from magnet_provider.diagnostic_text import core_failure_diagnostic


CleanupFailureKey = tuple[str | None, str | None, str]


def report_cleanup_failure(
    failures: set[CleanupFailureKey],
    *,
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
    failures.add(failure_key)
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
    except Exception:
        # The recorded key still makes finalization fail. Cleanup-event
        # publication failure must not strand resources not yet reached.
        pass


async def join_cleanup_task(task: asyncio.Task[object]) -> None:
    """Join owned cleanup before re-raising caller cancellation once."""

    owner = asyncio.current_task()
    if owner is None:
        raise RuntimeError("cleanup join requires an owning task")
    cancellation = await _wait_for_cleanup_exit(task, owner)
    try:
        task.result()
    except BaseException:
        if cancellation is None:
            raise
    if cancellation is not None:
        raise cancellation


async def close_server_and_services(
    server_http: httpx.AsyncClient,
    lane_resources: tuple[tuple[AnalysisLaneService, ProviderAPI], ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[CleanupFailureKey],
    interrupt_runtime: bool = False,
    hello_api: ProviderAPI | None,
) -> tuple[Exception, ...]:
    """Close delivery before interrupting or gracefully closing local analysis.

    The pinned HTTPX client enters its closed state before transport teardown,
    so even a failed teardown blocks later sends through this client. Mutation
    requests already handed to the transport remain uncertain and are still
    handled by the controller's reconciliation rules. A close failure is
    evidence to report, but must not strand later owners.
    """

    api_failures: list[Exception] = []
    if hello_api is not None:
        try:
            await hello_api.retire(owner=hello_api)
        except Exception as error:
            failure = error
            key = (None, None, "hello_api_retire")
            if key not in failures:
                failures.add(key)
                try:
                    event_logging.emit(_events.ProviderHelloFailed(detail=core_failure_diagnostic(error)))
                except Exception as reporting_error:
                    failure = ExceptionGroup(
                        "Provider Hello retirement and its diagnostic failed.",
                        (error, reporting_error),
                    )
            api_failures.append(failure)
    for service, intake_api in lane_resources:
        try:
            await intake_api.retire(owner=intake_api)
        except Exception as error:
            failure = error
            identity = service.identity
            key = (identity.implementation_ref, "intake_api", "intake_api_retire")
            if key not in failures:
                failures.add(key)
                try:
                    event_logging.emit(_events.CleanupFailed(
                        operation="intake_api_retire", reason=core_failure_diagnostic(error),
                        implementation_ref=identity.implementation_ref,
                        analysis_kind_ref=identity.analysis_kind_ref,
                        resource_name="intake_api",
                    ))
                except Exception as reporting_error:
                    failure = ExceptionGroup(
                        "Provider intake retirement and its diagnostic failed.",
                        (error, reporting_error),
                    )
            api_failures.append(failure)
    await _attempt_cleanup(
        server_http.aclose(),
        event_logging=event_logging,
        failures=failures,
        operation="server_http_close",
    )
    await _close_analysis_runtimes(
        tuple(service for service, _api in lane_resources),
        event_logging=event_logging,
        failures=failures,
        interrupt_runtime=interrupt_runtime,
    )
    return tuple(api_failures)


async def finalize_provider(
    server_http: httpx.AsyncClient,
    provider_client: ProviderHttpClient | None,
    lane_resources: tuple[tuple[AnalysisLaneService, ProviderAPI], ...],
    loop: asyncio.AbstractEventLoop,
    installed_signal_handlers: tuple[signal.Signals, ...],
    failures: set[CleanupFailureKey],
    *,
    terminal_handoff: TerminalHandoff,
    hello_api: ProviderAPI | None,
) -> tuple[Exception, ...]:
    """Close process-owned resources under one final-cleanup policy snapshot."""

    event_logging = ProviderEventLogging.load()
    await _attempt_cleanup(
        terminal_handoff.retire(),
        event_logging=event_logging,
        failures=failures,
        operation="terminal_handoff_retire",
    )
    api_failures = await close_server_and_services(
        server_http,
        lane_resources,
        event_logging=event_logging,
        failures=failures,
        hello_api=hello_api,
    )
    if provider_client is not None:
        await _attempt_cleanup(
            provider_client.join_response_cleanup(),
            event_logging=event_logging,
            failures=failures,
            operation="provider_response_cleanup_join",
        )
    _remove_signal_handlers(
        loop,
        installed_signal_handlers,
        event_logging=event_logging,
        failures=failures,
    )
    return api_failures


async def _attempt_cleanup(
    cleanup: Awaitable[None],
    *,
    event_logging: ProviderEventLogging,
    failures: set[CleanupFailureKey],
    operation: str,
) -> None:
    """Report a bounded operation fact while allowing later cleanup."""

    try:
        await cleanup
    except Exception:
        report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation=operation,
        )


async def _attempt_runtime_cleanup(
    identity: AnalysisImplementationIdentity,
    cleanup: Awaitable[None],
    *,
    event_logging: ProviderEventLogging,
    failures: set[CleanupFailureKey],
) -> None:
    try:
        await cleanup
    except AnalysisRuntimeCleanupError as error:
        for operation in error.operations:
            report_cleanup_failure(
                failures,
                event_logging=event_logging,
                operation=operation,
                identity=identity,
                resource_name="runtime",
            )
    except Exception:
        report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="analysis_runtime_close",
            identity=identity,
            resource_name="runtime",
        )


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
        except Exception:
            break
    return cancellation


async def _close_analysis_runtimes(
    services: tuple[AnalysisLaneService, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[CleanupFailureKey],
    interrupt_runtime: bool,
) -> None:
    """Start every child cleanup before waiting for any one child to finish."""

    async with asyncio.TaskGroup() as tasks:
        for service in services:
            tasks.create_task(
                _attempt_runtime_cleanup(
                    service.identity,
                    (
                        service.interrupt()
                        if interrupt_runtime
                        else service.aclose()
                    ),
                    event_logging=event_logging,
                    failures=failures,
                ),
                name=(
                    "provider-runtime-cleanup:"
                    f"{service.identity.implementation_ref}"
                ),
            )


def _remove_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    handlers: tuple[signal.Signals, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[CleanupFailureKey],
) -> None:
    for handled_signal in reversed(handlers):
        try:
            loop.remove_signal_handler(handled_signal)
        except Exception:
            report_cleanup_failure(
                failures,
                event_logging=event_logging,
                operation="signal_handler_remove",
            )
