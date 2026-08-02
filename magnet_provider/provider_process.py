"""Compose and own the production provider process.

This module joins startup files, shared external clients, lane services, status
projection, signals, bounded drain, and ordered parent cleanup. Each lane
service owns terminal recovery, activation, and serial admission; this process
root owns their composition and shared lifetime.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
import logging
import math
from pathlib import Path
import random
import re
import signal
import ssl
import sys
import time
from typing import NoReturn, TypeAlias, TypeVar

import httpx

from magnet_provider.analysis_implementation import (
    AnalysisImplementationIdentity,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeCleanupError,
)
from magnet_provider.analysis_lane_service import (
    AnalysisImplementationPreparationStartupError,
    AnalysisLanePace as _Pace,
    AnalysisLaneService,
    InvalidAnalysisRuntimeOwnerStartupError,
    validate_analysis_lane_startup,
)
from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)
from magnet_provider.provider_event_logging import (
    ProviderEventLogging,
)
from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.provider_hello import (
    MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
    PreparedProviderHello,
    ProviderHelloAnalysisOffering,
    ProviderHelloUnavailable,
    prepare_provider_hello,
)
from magnet_provider.provider_policy import (
    ProviderSharedPolicy,
    require_shutdown_drain_limit,
)
from magnet_provider.provider_product import (
    ConfiguredProvider,
    ProviderProduct,
)
from magnet_provider.provider_status import (
    STATUS_PATH,
    ProviderStatusBoard,
    StatusPublishError,
    read_provider_status,
)
from magnet_provider.protocol_values import render_api_utc_timestamp
from magnet_provider.startup_documents import (
    PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
    ProviderSigningCredential,
    parse_provider_signing_credential,
)
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    TerminalIntentError,
)


_TERMINAL_INTENT_DIRECTORY = Path("/var/lib/magnet-provider")
_OPERATOR_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_CONFIG_MAX_BYTES = 64 * 1024
_CA_CERTIFICATE_MAX_BYTES = 64 * 1024
_SIGNING_CREDENTIAL_PATH = Path(
    "/run/secrets/magnet-provider/provider.signing.private.json"
)
_LOG_FORMAT = "%(levelname)s %(message)s"


_OperationResult = TypeVar("_OperationResult")
_CleanupFailureKey = tuple[str | None, str | None, str]
_ProcessOperation = Callable[[_Pace], Awaitable[_OperationResult]]








class _ProcessOperationFailed(RuntimeError):
    """A process-owned operation could not reach its native result."""


class _OperationGroupStop(RuntimeError):
    """One process operation decided the outcome and its siblings must stop."""


class _OperationExitedEarly(RuntimeError):
    """A process operation returned while the provider was still serving."""


@dataclass(slots=True)
class _OperationGroupState:
    stop_event: asyncio.Event
    owner: asyncio.Task[object] | None
    # None remains when a sibling interruption prevents a native outcome.
    outcomes: list[int | BaseException | None]
    stopping_siblings: asyncio.Event = field(default_factory=asyncio.Event)

    def record_outcome_and_stop_siblings(
        self, index: int, outcome: int | BaseException
    ) -> NoReturn:
        self.outcomes[index] = outcome
        self.stopping_siblings.set()
        raise _OperationGroupStop

    async def run(
        self, index: int, operation: _ProcessOperation[int], pace: _Pace
    ) -> None:
        try:
            exit_code = await operation(pace)
        except asyncio.CancelledError as error:
            if self.owner is not None and self.owner.cancelling():
                raise
            if self.stopping_siblings.is_set():
                raise
            self.record_outcome_and_stop_siblings(index, error)
        except Exception as error:
            self.record_outcome_and_stop_siblings(index, error)
        if self.stop_event.is_set():
            self.outcomes[index] = exit_code
            return
        outcome = _OperationExitedEarly() if exit_code == 0 else exit_code
        self.record_outcome_and_stop_siblings(index, outcome)

    def result(self) -> int:
        has_nonzero_exit = False
        for outcome in self.outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None and outcome != 0:
                has_nonzero_exit = True
        return 1 if has_nonzero_exit else 0


class _StartupValidationError(RuntimeError):
    """One startup stage plus a code-owned, input-redacting reason.

    Callers may preserve messages only from validation boundaries whose errors
    never interpolate operator values. Keeping that rule at the wrapping sites
    makes a future parser responsible for proving its diagnostics safe before
    they can enter the production log.
    """

    def __init__(self, *, stage: str, detail: str) -> None:
        # Stages are local ownership labels, not a centrally enumerated state
        # machine. Their shared grammar keeps direct log rendering safe without
        # making every new startup boundary update a second authority.
        if type(stage) is not str or _OPERATOR_NAME.fullmatch(stage) is None:
            raise ValueError(
                "startup validation stage must be a bounded safe token"
            )
        if type(detail) is not str or not detail:
            raise TypeError("startup validation detail must be non-empty text")
        self.stage = stage
        self.detail = detail
        super().__init__(f"{stage}: {detail}")






def _report_cleanup_failure(
    failures: set[_CleanupFailureKey],
    *,
    event_logging: ProviderEventLogging,
    operation: str,
    reason: str | None = None,
    identity: AnalysisImplementationIdentity | None = None,
    resource_name: str | None = None,
) -> None:
    """Send each deduplicated failure through its cleanup campaign policy."""

    owner_key = None if identity is None else identity.implementation_ref
    failure_key = (owner_key, resource_name, operation)
    if failure_key in failures:
        return
    failures.add(failure_key)
    provider_event = "cleanup_failed"
    message = f"{provider_event=}; {operation=}"
    if reason is not None:
        message += f"; {reason=}"
    if identity is not None and resource_name is not None:
        message += (
            f"; {identity.implementation_ref=}; "
            f"{identity.analysis_kind_ref=}; {identity.runner_ref=}; "
            f"{resource_name=}"
        )
    event_logging.cleanup_failed(message)


def _close_terminal_intent_stores(
    services: tuple[AnalysisLaneService, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    for service in reversed(services):
        _close_terminal_intent_store(
            service,
            event_logging=event_logging,
            failures=failures,
        )


def _close_terminal_intent_store(
    service: AnalysisLaneService,
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    try:
        service.close_terminal_intents()
    except TerminalIntentError as error:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="terminal_intent_store_close",
            reason=error.reason,
            identity=service.identity,
            resource_name="terminal_intent_store",
        )
    except Exception:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="terminal_intent_store_close",
            identity=service.identity,
            resource_name="terminal_intent_store",
        )


async def _attempt_cleanup(
    cleanup: Awaitable[None],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
    operation: str,
) -> None:
    """Report a bounded operation fact while allowing later cleanup."""

    try:
        await cleanup
    except Exception:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation=operation,
        )


async def _attempt_runtime_cleanup(
    identity: AnalysisImplementationIdentity,
    cleanup: Awaitable[None],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    try:
        await cleanup
    except AnalysisRuntimeCleanupError as error:
        for operation in error.operations:
            _report_cleanup_failure(
                failures,
                event_logging=event_logging,
                operation=operation,
                identity=identity,
                resource_name="runtime",
            )
    except Exception:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="analysis_runtime_close",
            identity=identity,
            resource_name="runtime",
        )


async def _join_cleanup_task(task: asyncio.Task[None]) -> None:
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


async def _wait_for_cleanup_exit(
    task: asyncio.Task[None], owner: asyncio.Task[object]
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


async def _close_server_and_implementations(
    server_http: httpx.AsyncClient,
    services: tuple[AnalysisLaneService, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
    interrupt_runtime: bool = False,
) -> None:
    """Close delivery before interrupting or gracefully closing local analysis.

    The pinned HTTPX client enters its closed state before transport teardown,
    so even a failed teardown blocks later sends through this client. Mutation
    requests already handed to the transport remain uncertain and are still
    handled by the controller's reconciliation rules. A close failure is
    evidence to report, but must not strand later owners.
    """

    await _attempt_cleanup(
        server_http.aclose(),
        event_logging=event_logging,
        failures=failures,
        operation="server_http_close",
    )
    await _close_analysis_runtimes(
        services,
        event_logging=event_logging,
        failures=failures,
        interrupt_runtime=interrupt_runtime,
    )


async def _close_analysis_runtimes(
    services: tuple[AnalysisLaneService, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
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


async def _publish_provider_hello(
    pace: _Pace,
    *,
    product: ProviderProduct,
    policy: ProviderSharedPolicy,
    provider_ref: str,
    provider_client: ProviderHttpClient,
    stop_event: asyncio.Event,
) -> int:
    """Publish the current product presentation until process shutdown."""

    while not stop_event.is_set():
        outcome = await provider_client.publish_hello(
            _prepare_product_hello(product, policy, provider_ref)
        )
        # Each periodic response is a new observation. Load after the request so
        # a policy change is visible at the next completed publication
        # without consulting policy separately for its outcome branches.
        event_logging = ProviderEventLogging.load()
        if type(outcome) is ProviderHelloUnavailable:
            provider_event = "provider_hello_unavailable"
            event_logging.provider_hello_unavailable(f"{provider_event=}")
        else:
            provider_event = "provider_hello_published"
            accepted_at = render_api_utc_timestamp(outcome)
            event_logging.provider_hello_published(
                f"{provider_event=}; {accepted_at=}"
            )
        if await pace(stop_event, policy.hello_publication_interval_seconds):
            return 0
    return 0


async def _finalize_provider(
    server_http: httpx.AsyncClient,
    provider_client: ProviderHttpClient | None,
    services: tuple[AnalysisLaneService, ...],
    loop: asyncio.AbstractEventLoop,
    installed_signal_handlers: tuple[signal.Signals, ...],
    failures: set[_CleanupFailureKey],
) -> None:
    """Close process-owned resources under one final-cleanup policy snapshot."""

    event_logging = ProviderEventLogging.load()
    await _close_server_and_implementations(
        server_http,
        services,
        event_logging=event_logging,
        failures=failures,
    )
    if provider_client is not None:
        await _attempt_cleanup(
            provider_client.join_response_cleanup(),
            event_logging=event_logging,
            failures=failures,
            operation="provider_response_cleanup_join",
        )
    if services:
        _close_terminal_intent_stores(
            services,
            event_logging=event_logging,
            failures=failures,
        )
    _remove_signal_handlers(
        loop,
        installed_signal_handlers,
        event_logging=event_logging,
        failures=failures,
    )


def _remove_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    handlers: tuple[signal.Signals, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    for handled_signal in reversed(handlers):
        try:
            loop.remove_signal_handler(handled_signal)
        except Exception:
            _report_cleanup_failure(
                failures,
                event_logging=event_logging,
                operation="signal_handler_remove",
            )


async def _run_process_operations(
    pace: _Pace,
    *,
    operations: tuple[tuple[str, _ProcessOperation[int]], ...],
    stop_event: asyncio.Event,
) -> int:
    """Join every process operation and preserve declared failure precedence."""

    state = _OperationGroupState(
        stop_event,
        asyncio.current_task(),
        [None] * len(operations),
    )

    try:
        async with asyncio.TaskGroup() as tasks:
            for index, (key, operation) in enumerate(operations):
                tasks.create_task(
                    state.run(index, operation, pace),
                    name=f"provider-operation:{key}",
                )
    except* _OperationGroupStop:
        pass
    return state.result()


async def _run_provider(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Recover retained API work before loading new-analysis authority."""

    configured, credential = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Prove every local Server A fact before opening the connection pool, so a
    # configuration failure has no live transport that must be unwound.
    server_tls_trust = _load_server_tls_trust(configured.shared)
    provider_http_profile = _prepare_provider_http_profile(
        configured.shared, credential
    )
    server_http = _open_server_http_client(server_tls_trust)
    provider_client: ProviderHttpClient | None = None
    services: list[AnalysisLaneService] = []
    stop_event = asyncio.Event()
    status_board = ProviderStatusBoard(
        STATUS_PATH,
        tuple(item.identity.implementation_ref for item in product.implementations),
        stop_event,
    )
    loop = asyncio.get_running_loop()
    installed_signal_handlers: list[signal.Signals] = []
    # Inner interruption and final teardown share bounded evidence: each owned
    # cleanup operation is published once before later cleanup can block.
    cleanup_failures: set[_CleanupFailureKey] = set()
    forced_shutdown = asyncio.Event()

    try:
        for handled_signal in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(handled_signal, stop_event.set)
            installed_signal_handlers.append(handled_signal)
        provider_client = ProviderHttpClient(
            http_client=server_http,
            profile=provider_http_profile,
            clock=lambda: int(time.time()),
        )
        for spec in configured.lanes:
            services.append(
                AnalysisLaneService(
                    spec,
                    FileTerminalIntentStore(
                        _TERMINAL_INTENT_DIRECTORY
                        / spec.implementation.terminal_state_slot,
                        server_a_origin=provider_client.origin,
                        provider_ref=credential.provider_ref,
                    ),
                )
            )
        operations = (
            *(
                (
                    item.identity.implementation_ref,
                    partial(
                        item.run,
                        credential=credential,
                        provider_client=provider_client,
                        status_board=status_board,
                        forced_shutdown=forced_shutdown,
                    ),
                )
                for item in services
            ),
            (
                "hello",
                partial(
                    _publish_provider_hello,
                    product=product,
                    policy=configured.shared,
                    provider_ref=credential.provider_ref,
                    provider_client=provider_client,
                    stop_event=stop_event,
                ),
            ),
        )

        async def force_close() -> None:
            forced_shutdown.set()
            # Forced interruption is its own cleanup campaign. A fresh snapshot
            # may differ from the later final-cleanup policy without splitting
            # the related failures reported within either campaign.
            event_logging = ProviderEventLogging.load()
            cleanup = asyncio.create_task(
                _close_server_and_implementations(
                    server_http,
                    tuple(services),
                    event_logging=event_logging,
                    failures=cleanup_failures,
                    interrupt_runtime=True,
                ),
                name="provider-forced-cleanup",
            )
            await _join_cleanup_task(cleanup)

        try:
            exit_code = await _run_with_shutdown_drain(
                partial(
                    _run_process_operations,
                    operations=operations,
                    stop_event=stop_event,
                ),
                pace=_paced_wait,
                task_name="provider-operations",
                status_board=status_board,
                shutdown_drain_timeout=(
                    configured.shared.shutdown_drain_timeout_seconds
                ),
                force_close=force_close,
            )
        except _ProcessOperationFailed:
            exit_code = 1
    finally:
        # Repeated signals remain idempotent stop requests. External task
        # cancellation waits for owned cleanup; Docker's outer stop fence owns
        # hard preemption if a cleanup operation never returns.
        finalizer = asyncio.create_task(
            _finalize_provider(
                server_http,
                provider_client,
                tuple(services),
                loop,
                tuple(installed_signal_handlers),
                cleanup_failures,
            ),
            name="provider-final-cleanup",
        )
        await _join_cleanup_task(finalizer)
    if cleanup_failures:
        return 1
    return exit_code


async def _validate_startup(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Validate mounted inputs without implementation activation or network requests."""

    # This local name owns the established structured diagnostic field rendered
    # below; debug interpolation keeps its label mechanically checked.
    plan, credential = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Preflight proves the same local trust and signing facts as runtime, but
    # deliberately leaves connection-pool ownership to runtime activation.
    _load_server_tls_trust(plan.shared)
    _prepare_provider_http_profile(plan.shared, credential)
    _prepare_product_hello(product, plan.shared, credential.provider_ref)
    # Shared prerequisites precede implementation-owned reads in runtime too. This
    # keeps competing-invalid-input precedence identical without moving model
    # preparation ahead of retained-terminal recovery in the live path.
    for spec in plan.lanes:
        validate_analysis_lane_startup(spec, credential)
    # A successful validation command is one completed observation. Load here,
    # after all checks, so failed preflight does not choose unused event policy.
    event_logging = ProviderEventLogging.load()
    provider_event = "startup_validated"
    event_logging.startup_validated(
        f"{provider_event=}; {product.product_id=}; {plan.config_schema_id=}"
    )
    return 0


def _prepare_product_hello(
    product: ProviderProduct,
    policy: ProviderSharedPolicy,
    provider_ref: str,
) -> PreparedProviderHello:
    """Read the product's current human-facing presentation in product order."""

    offerings = tuple(
        ProviderHelloAnalysisOffering(
            analysis_kind_ref=(
                implementation.identity.analysis_kind_ref
            ),
            description=_read_regular_file(
                implementation.hello_description_path,
                maximum_bytes=(
                    4 * MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS
                ),
            ).decode("utf-8"),
        )
        for implementation in product.implementations
    )
    return prepare_provider_hello(
        provider_ref=provider_ref,
        display_name=policy.hello_display_name,
        description=policy.hello_description,
        analysis_offerings=offerings,
    )


def _load_startup_inputs(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> tuple[ConfiguredProvider, ProviderSigningCredential]:
    """Load process configuration and signing identity ahead of recovery."""

    try:
        config = _load_config(
            product,
            config_path,
            maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
        )
    except (TypeError, ValueError) as error:
        raise _StartupValidationError(
            stage="provider_config",
            detail=str(error),
        ) from None
    try:
        credential = _load_signing_credential(_SIGNING_CREDENTIAL_PATH)
    except (TypeError, ValueError) as error:
        # The credential parser deliberately names only structural or
        # cryptographic defects; it never renders key or identity values.
        raise _StartupValidationError(
            stage="signing_credential",
            detail=str(error),
        ) from None
    return config, credential








def _prepare_provider_http_profile(
    config: ProviderSharedPolicy,
    credential: ProviderSigningCredential,
) -> ProviderHttpProfile:
    """Validate signed Server A channel facts without acquiring a transport."""

    try:
        return ProviderHttpProfile(
            origin=config.server_a_origin,
            credential_ref=credential.credential_ref,
            private_key=credential.private_key,
            http_io_timeout_seconds=config.server_a_http_io_timeout_seconds,
        )
    except (TypeError, ValueError) as error:
        raise _StartupValidationError(
            stage="provider_client",
            detail=str(error),
        ) from None


def _load_server_tls_trust(
    config: ProviderSharedPolicy,
) -> bool | ssl.SSLContext:
    """Validate private Server A trust without opening a live HTTP transport."""

    verify: bool | ssl.SSLContext = True
    ca_path = config.server_a_tls_ca_certificate_path
    if ca_path is not None:
        try:
            raw = _read_regular_file(
                ca_path,
                maximum_bytes=_CA_CERTIFICATE_MAX_BYTES,
            )
            verify = ssl.create_default_context(cadata=raw.decode("ascii"))
        except (UnicodeError, ValueError, ssl.SSLError):
            raise _StartupValidationError(
                stage="server_a_tls_trust",
                detail="Server A TLS CA certificate is unreadable or invalid",
            ) from None
    return verify


def _open_server_http_client(
    verify: bool | ssl.SSLContext,
) -> httpx.AsyncClient:
    """Open the sole Server A transport with its independently prepared trust."""

    return httpx.AsyncClient(
        timeout=None,
        trust_env=False,
        verify=verify,
    )


async def _run_with_shutdown_drain(
    operation: _ProcessOperation[_OperationResult],
    *,
    pace: _Pace,
    task_name: str,
    status_board: ProviderStatusBoard,
    shutdown_drain_timeout: float,
    force_close: Callable[[], Awaitable[None]],
) -> _OperationResult:
    """Own graceful drain and forced cutoff without knowing operation policy."""

    stop_event = status_board.stop_event
    cutoff_event = asyncio.Event()

    async def pace_with_shutdown_cutoff(
        interrupt: asyncio.Event | None,
        interval: float,
    ) -> bool:
        # None marks delay-only work that may drain through graceful stop. The
        # private cutoff still wakes it before effect-capable owners close.
        return await pace(
            cutoff_event if interrupt is None else interrupt,
            interval,
        )

    operation_task = asyncio.create_task(
        operation(pace_with_shutdown_cutoff),
        name=task_name,
    )
    stop_waiter = asyncio.create_task(stop_event.wait(), name="provider-stop")
    try:
        done, _ = await asyncio.wait(
            (operation_task, stop_waiter),
            return_when=asyncio.FIRST_COMPLETED,
        )
        stop_observed = stop_waiter in done
        if not stop_observed:
            stop_waiter.cancel()
            await _join_task(stop_waiter)
            # A signal can land after the operation wins but before its stop
            # waiter is joined. Preserve the observable stopping transition.
            stop_observed = stop_event.is_set()
        # A provider may run for a long time. Sample policy when its operation
        # or stop is observed, so this shutdown decision is internally
        # consistent without freezing logging policy at process startup.
        event_logging = ProviderEventLogging.load()
        if stop_observed:
            try:
                status_board.publish_stopping()
            except StatusPublishError:
                provider_event = "status_publish_failed"
                event_logging.status_publish_failed(f"{provider_event=}")
                raise _ProcessOperationFailed from None
            drain = asyncio.timeout(shutdown_drain_timeout)
            try:
                async with drain:
                    # Drain waits for termination only. Classify the task's
                    # result below through the same process-failure boundary.
                    await asyncio.wait((operation_task,))
            except TimeoutError:
                provider_event = "shutdown_forced"
                event_logging.shutdown_forced(f"{provider_event=}")
                cutoff_event.set()
                try:
                    await force_close()
                finally:
                    await _join_task(operation_task)
                raise _ProcessOperationFailed from None
        operation_error = None if operation_task.cancelled() else operation_task.exception()
        if operation_task.cancelled() or operation_error is not None:
            provider_event = "provider_operations_failed"
            event_logging.provider_operations_failed(f"{provider_event=}")
            try:
                status_board.publish_fatal()
            except StatusPublishError:
                provider_event = "status_publish_failed"
                event_logging.status_publish_failed(f"{provider_event=}")
            if operation_error is not None:
                raise operation_error
            raise _ProcessOperationFailed from None
        return operation_task.result()
    finally:
        stop_waiter.cancel()
        await _join_task(stop_waiter)
        if not operation_task.done():
            stop_event.set()
            cutoff_event.set()
            await force_close()
            await _join_task(operation_task)


async def _paced_wait(
    stop_event: asyncio.Event | None,
    interval: float,
) -> bool:
    """Wait with jitter; return whether an optional stop authority interrupted."""

    delay = random.uniform(interval * 0.8, interval * 1.2)
    if stop_event is None:
        await asyncio.sleep(delay)
        return False
    try:
        async with asyncio.timeout(delay):
            await stop_event.wait()
    except TimeoutError:
        return False
    return True


def _load_config(
    product: ProviderProduct,
    path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> ConfiguredProvider:
    """Read the configured file and delegate its document contract."""

    raw = _read_regular_file(path, maximum_bytes=_CONFIG_MAX_BYTES)
    configured = product.configure(raw)
    # Product decoders cannot grant more shutdown authority than deployment.
    require_shutdown_drain_limit(
        configured.shared, maximum_shutdown_drain_seconds
    )
    return configured


def _load_signing_credential(path: Path) -> ProviderSigningCredential:
    """Read the configured file and delegate its credential contract."""

    raw = _read_regular_file(
        path,
        maximum_bytes=PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
    )
    return parse_provider_signing_credential(raw)


def _read_regular_file(path: Path, *, maximum_bytes: int) -> bytes:
    """Read a bounded regular file without following links or blocking on devices."""

    try:
        return read_bounded_regular_file(path, maximum_bytes=maximum_bytes)
    except LocalInputSnapshotError as error:
        if error.reason is LocalInputFailureReason.TOO_LARGE:
            raise ValueError("provider local file is too large") from None
        raise ValueError("provider local file is unreadable") from None


async def _join_task(task: asyncio.Task[object]) -> None:
    """Join sole-owned cleanup while consuming cancellation at this boundary."""

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break


def _usage(program_name: str) -> int:
    print(
        f"usage: {program_name} "
        "((run | validate-startup) PROVIDER_TOML "
        "--maximum-shutdown-drain-seconds SECONDS | healthcheck | status)",
        file=sys.stderr,
    )
    return 2


def _configure_process_logging() -> None:
    """Keep reviewed package events separate from dependency diagnostics."""

    logging.basicConfig(
        level=logging.WARNING,
        format=_LOG_FORMAT,
        force=True,
    )
    # Logger levels are not reapplied when a child record propagates. Set the
    # root sink's threshold too, so a dependency that enables its own INFO
    # logger still cannot bypass the process-owned boundary.
    for handler in logging.getLogger().handlers:
        handler.setLevel(logging.WARNING)

    provider_logger = logging.getLogger("magnet_provider")
    for handler in tuple(provider_logger.handlers):
        provider_logger.removeHandler(handler)
        handler.close()
    provider_handler = logging.StreamHandler()
    # Package event sites own their reviewed severity or deliberate sink. Keep
    # the package transport open through DEBUG so those live choices take effect.
    provider_handler.setLevel(logging.DEBUG)
    provider_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    provider_logger.addHandler(provider_handler)
    provider_logger.setLevel(logging.DEBUG)
    provider_logger.propagate = False


def main(
    product: ProviderProduct,
    argv: list[str] | None = None,
    /,
    *,
    program_name: str = "provider-product",
) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    match arguments:
        case ["healthcheck"]:
            try:
                status_value = read_provider_status(STATUS_PATH)
            except ValueError:
                return 1
            return 0 if status_value == "ready" else 1
        case ["status"]:
            try:
                status_value = read_provider_status(STATUS_PATH)
            except ValueError:
                return 1
            # This operator command returns the lifecycle record on stdout;
            # Docker's healthcheck uses the separate, silent exit-code case.
            print(status_value)
            return 0
        case [
            ("run" | "validate-startup") as command,
            config_path,
            "--maximum-shutdown-drain-seconds",
            maximum_drain_text,
        ]:
            try:
                maximum_drain = float(maximum_drain_text)
            except ValueError:
                return _usage(program_name)
            if not math.isfinite(maximum_drain) or maximum_drain <= 0:
                return _usage(program_name)
            _configure_process_logging()
            match command:
                case "run":
                    operation = partial(_run_provider, product)
                case "validate-startup":
                    operation = partial(_validate_startup, product)
            try:
                return asyncio.run(
                    operation(
                        Path(config_path),
                        maximum_shutdown_drain_seconds=maximum_drain,
                    )
                )
            except AnalysisImplementationPreparationStartupError as error:
                failure_facts = (
                    f"{error.stage=}; {error.identity.implementation_ref=}; "
                    f"{error.identity.analysis_kind_ref=}; "
                    f"{error.preparation_stage=}; {error.detail=}"
                )
            except InvalidAnalysisRuntimeOwnerStartupError as error:
                failure_facts = (
                    f"{error.stage=}; {error.identity.implementation_ref=}; "
                    f"{error.identity.analysis_kind_ref=}; {error.detail=}"
                )
            except _StartupValidationError as error:
                failure_facts = f"{error.stage=}; {error.detail=}"
            except Exception:
                failure_facts = ""
            # Command failure is observed only after the operation has ended.
            # Load once here so subtype-specific evidence and the command's
            # destination cannot see different policy snapshots.
            event_logging = ProviderEventLogging.load()
            if command == "run":
                provider_event = "process_failed"
                report_failure = event_logging.process_failed
            else:
                provider_event = "startup_validation_failed"
                report_failure = event_logging.startup_validation_failed
            message = f"{provider_event=}"
            if failure_facts:
                message += f"; {failure_facts}"
            report_failure(message)
            return 2
        case _:
            return _usage(program_name)
