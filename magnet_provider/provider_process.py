"""Compose and own the production provider process.

This module joins startup files, shared external clients, lane services, status
projection, signals, bounded drain, and ordered parent cleanup. Final request
publication belongs to the shared outbox after its durable acknowledgment.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import partial
import logging
import math
from pathlib import Path
import re
import signal
import sys


from provider_core.ownership import AttemptClaims, LiveAttemptLimits
from provider_core.lifetime import ProviderLifetime
from provider_core.controller import ControllerFailed
from provider_core.execution import AttemptExecutor, ExecutionFailed, ExecutionRefused, ExecutionStopped, ObservationGapExpired
from provider_core.shared_delivery_client import SharedDeliveryClient
import magnet_provider.provider_events as _events
from magnet_provider.diagnostic_text import core_failure_diagnostic
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.task_boundary import contain_task_exit
from provider_core.api_config import ApiPublicationMaterial, ApiSettings, HttpsSettings, https_settings
from provider_core.signing import SigningIdentity
from provider_core.hello import AnalysisOffering, hello_body
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity, ScientificRetryPolicyError
from magnet_provider.analysis_lane_service import (
    AnalysisImplementationPreparationStartupError,
    AnalysisLaneService,
    InvalidAnalysisRuntimeStartupError,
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
from magnet_provider.provider_cleanup import (
    CleanupFailureKey,
    close_server_and_services,
    remove_signal_handlers,
    join_cleanup_task,
)

from magnet_provider.provider_policy import (
    ProviderSharedPolicy,
    require_shutdown_drain_limit,
)
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    paced_wait,
    require_provider_pace,
)
from magnet_provider.provider_product import (
    ConfiguredProvider,
    ProviderProduct,
)
from magnet_provider.provider_status import (
    STATUS_PATH,
    ProviderStatusBoard,
    read_provider_status,
)
from magnet_provider.provider_supervision import (
    ProcessOperationFailed,
    run_process_operations,
    run_with_shutdown_drain,
)
from provider_core.credential import (
    MAX_CREDENTIAL_BYTES,
    ProviderCredential,
    parse_provider_credential,
)
_OPERATOR_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
PROVIDER_CONFIG_MAX_BYTES = 64 * 1024
_SIGNING_CREDENTIAL_PATH = Path(
    "/run/secrets/magnet-provider/provider.signing.private.json"
)
_LOG_FORMAT = "%(levelname)s %(message)s"
# A corrected API catalog should become visible without waiting for the hourly
# directory heartbeat. This caps only retries of a verified rejected hello.
_HELLO_REJECTION_RETRY_MAX_SECONDS = 60
_PROVIDER_LIFETIME_ROOT = Path("/run/magnet-provider-lifetime")


class _StartupValidationError(RuntimeError):
    """One startup stage plus a code-owned, input-redacting reason.

    Callers may preserve messages only from validation boundaries whose errors
    never interpolate operator values. Keeping that rule at the wrapping sites
    makes a future parser responsible for proving its diagnostics safe before
    they can enter the production log.
    """

    def __init__(
        self, *, stage: str, detail: str,
        identity: AnalysisImplementationIdentity | None = None,
    ) -> None:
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
        self.identity = identity
        super().__init__(f"{stage}: {detail}")


def _report_hello_failure(failure):
    ProviderEventLogging.load().emit(_events.ProviderHelloFailed(
        detail=core_failure_diagnostic(failure),
    ))


async def _publish_provider_hello(
    pace: ProviderPace,
    *,
    configured: ConfiguredProvider,
    provider_ref: str,
    hello_api: ProviderAPI,
    stop_event: asyncio.Event,
    status_board: ProviderStatusBoard,
) -> int:
    """Publish a fresh complete snapshot using this operation's own transport."""

    require_provider_pace(pace)
    if not isinstance(stop_event, asyncio.Event):
        raise TypeError("provider hello stop event is invalid")
    interval = configured.shared.hello_publication_interval_seconds
    while not stop_event.is_set():
        offerings = _read_configured_hello_offerings(configured)
        retry_after = None
        try:
            accepted = await hello_api.publish_hello(
                provider_ref=provider_ref,
                display_name=configured.shared.hello_display_name,
                description=configured.shared.hello_description,
                analysis_offerings=offerings,
                owner=hello_api,
            )
        except ApiFailure as failure:
            try:
                await hello_api.retire(owner=hello_api)
            except Exception as retirement_error:
                _report_hello_failure(retirement_error)
                raise
            retry_after = failure.retry_after_seconds
            if failure.status == 404 and failure.problem_code == "resource_not_found":
                status_board.set_hello_rejected(True)
                interval = min(interval, _HELLO_REJECTION_RETRY_MAX_SECONDS)
                ProviderEventLogging.load().emit(_events.ProviderHelloRejected(
                    analysis_kind_refs=tuple(
                        lane.implementation.identity.analysis_kind_ref
                        for lane in configured.lanes
                    ),
                    retry_interval_seconds=str(interval),
                    minimum_delay_seconds=None if not retry_after else str(retry_after),
                    detail=core_failure_diagnostic(failure),
                    description=(
                        "Cannot publish the complete provider announcement: the API "
                        "returned resource_not_found. Analysis lanes continue using "
                        "their independent feed and Attempt authorization. The "
                        "complete configured announcement will be retried."
                    ),
                ))
            elif hello_api.can_refresh_hello(failure):
                ProviderEventLogging.load().emit(_events.ProviderHelloUnavailable(
                    detail=core_failure_diagnostic(failure),
                ))
            else:
                _report_hello_failure(failure)
                raise
        except ValueError as error:
            raise _StartupValidationError(stage="provider_hello", detail=str(error)) from None
        else:
            status_board.set_hello_rejected(False)
            interval = configured.shared.hello_publication_interval_seconds
            ProviderEventLogging.load().emit(
                _events.ProviderHelloPublished(accepted_at=accepted.accepted_at)
            )
        if await call_provider_pace(
            pace, stop_event, interval, minimum_delay_seconds=retry_after or None,
        ):
            return 0
    return 0


async def _run_provider_lifecycle(
    pace: ProviderPace,
    *,
    configured: ConfiguredProvider,
    credential: ProviderCredential,
    new_attempt_api,
    new_delivery_client,
    claims: AttemptClaims,
    lane_resources: tuple[tuple[AnalysisLaneService, ProviderAPI], ...],
    status_board: ProviderStatusBoard,
    forced_shutdown: asyncio.Event,
) -> int:
    """Run lanes with process-local ownership and one shared outbox intake."""

    return await run_process_operations(
        pace,
        operations=tuple(
            (
                service.identity.implementation_ref,
                partial(
                    service.run,
                    credential=credential,
                    intake_api=intake_api,
                    new_attempt_api=new_attempt_api,
                    new_delivery_client=new_delivery_client,
                    claims=claims,
                    status_board=status_board,
                    forced_shutdown=forced_shutdown,
                ),
            )
            for service, intake_api in lane_resources
        ),
        stop_event=status_board.stop_event,
    )


async def _run_provider(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Load process authority and run continual provider work."""

    configured, credential, credential_bytes = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Prove every local Server A fact before opening the connection pool, so a
    # configuration failure has no live transport that must be unwound.
    server_https, ca_bytes = _load_server_https_settings(configured.shared)
    api_settings = _prepare_api_settings(configured.shared, credential, server_https)
    publication = ApiPublicationMaterial(
        configured.shared.server_a_origin, credential.profile, configured.shared.server_a_topology,
        credential.provider_ref, configured.shared.server_a_http_io_timeout_seconds,
        configured.shared.server_a_retirement_seconds, credential_bytes, ca_bytes,
    )
    services = tuple(AnalysisLaneService(spec) for spec in configured.lanes)
    for service in services:
        service.prepare(credential)
    delivery = configured.shared.delivery
    def new_attempt_api():
        return ProviderAPI(
            api_settings.identity, api_settings.http.new_transport(),
            expected_topology=api_settings.expected_topology,
        )

    def new_delivery_client():
        return SharedDeliveryClient(delivery.endpoint, publication, exchange_seconds=delivery.exchange_seconds,
                                    retirement_seconds=delivery.retirement_seconds)

    maximum_attempts = 2 * len(configured.lanes)
    claims = AttemptClaims.live(limits=LiveAttemptLimits(
        maximum_attempts=maximum_attempts,
        maximum_control_bytes=maximum_attempts * 131072,
        maximum_pending_terminal_bytes=maximum_attempts * 2097152,
    ))
    lifetime = ProviderLifetime(_PROVIDER_LIFETIME_ROOT)
    hello_api: ProviderAPI | None = None
    lane_resources: list[tuple[AnalysisLaneService, ProviderAPI]] = []
    stop_event = asyncio.Event()
    status_board = ProviderStatusBoard(
        STATUS_PATH,
        tuple(
            lane.implementation.identity.implementation_ref
            for lane in configured.lanes
        ),
        stop_event,
    )
    loop = asyncio.get_running_loop()
    installed_signal_handlers: list[signal.Signals] = []
    # Inner interruption and final teardown share bounded evidence: each owned
    # cleanup failure is recorded once and publication is attempted once.
    cleanup_failures: dict[CleanupFailureKey, BaseException] = {}
    cleanup_diagnostics: dict[CleanupFailureKey, Exception] = {}
    cancellation: asyncio.CancelledError | None = None
    forced_shutdown = asyncio.Event()

    try:
        lifetime.open()
        for handled_signal in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(handled_signal, stop_event.set)
            installed_signal_handlers.append(handled_signal)
        hello_api = ProviderAPI(
            api_settings.identity, api_settings.http.new_transport(),
            expected_topology=api_settings.expected_topology,
        )
        for service in services:
            intake_api = new_attempt_api()
            lane_resources.append((service, intake_api))
        operations = (
            (
                "provider-lifecycle",
                partial(
                    _run_provider_lifecycle,
                    configured=configured,
                    credential=credential,
                    lane_resources=tuple(lane_resources),
                    status_board=status_board,
                    forced_shutdown=forced_shutdown,
                    new_attempt_api=new_attempt_api,
                    new_delivery_client=new_delivery_client,
                    claims=claims,
                ),
            ),
            (
                "hello",
                partial(
                    _publish_provider_hello,
                    configured=configured,
                    provider_ref=credential.provider_ref,
                    hello_api=hello_api,
                    stop_event=stop_event,
                    status_board=status_board,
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
                contain_task_exit(close_server_and_services,
                    tuple(lane_resources),
                    event_logging=event_logging,
                    failures=cleanup_failures,
                    diagnostics=cleanup_diagnostics,
                    interrupt_runtime=True,
                    hello_api=hello_api,
                ),
                name="provider-forced-cleanup",
            )
            try:
                await join_cleanup_task(cleanup)
            finally:
                if not cleanup.cancelled() and cleanup.exception() is None:
                    cleanup.result()

        try:
            exit_code = await run_with_shutdown_drain(
                partial(
                    run_process_operations,
                    operations=operations,
                    stop_event=stop_event,
                ),
                pace=paced_wait,
                task_name="provider-operations",
                status_board=status_board,
                shutdown_drain_timeout=(
                    configured.shared.shutdown_drain_timeout_seconds
                ),
                force_close=force_close,
            )
        except ProcessOperationFailed:
            exit_code = 1
    except asyncio.CancelledError as error:
        cancellation = error
        raise
    finally:
        # Repeated signals remain idempotent stop requests. External task
        # cancellation waits for owned cleanup. Normal deployment commands do
        # not force this supervisor to exit while that cleanup remains pending.
        finalizer = asyncio.create_task(
            contain_task_exit(_finish_provider_lifetime,
                lifetime, claims, tuple(lane_resources), hello_api, loop,
                tuple(installed_signal_handlers), cleanup_failures, cleanup_diagnostics,
            ),
            name="provider-final-cleanup",
        )
        try:
            await join_cleanup_task(finalizer)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
        retained = finalizer.result()
        if cancellation is None:
            cancellation = next((failure for failure in retained
                                 if isinstance(failure, asyncio.CancelledError)), None)
        independent = [failure for failure in retained if failure is not cancellation]
        if cancellation is not None and cancellation.__cause__ is not None:
            cause = cancellation.__cause__
            if all(cause is not failure for failure in independent):
                independent.insert(0, cause)
        if independent:
            failure = independent[0] if len(independent) == 1 else BaseExceptionGroup(
                "Provider cleanup retained independent resource or diagnostic failures.", independent,
            )
            if cancellation is not None:
                raise cancellation from failure
            raise failure
        if cancellation is not None:
            raise cancellation
    if cleanup_failures:
        return 1
    return exit_code


def _owned_attempts(claims, lane_resources):
    # The SDK registry retains accepted owners; the lane additionally keeps a
    # controller refused before claiming capacity. These are the actual owners.
    return tuple(dict.fromkeys((
        *claims.live_owners(),
        *(service.current_controller for service, _api in lane_resources
          if service.current_controller is not None),
    )))


async def _settle_attempts(claims, lane_resources, failures):
    for controller in _owned_attempts(claims, lane_resources):
        if controller.shutdown_ready:
            continue
        try:
            if not controller.work_settled:
                try:
                    await contain_task_exit(controller.settle)
                except ControllerFailed as error:
                    if not controller.shutdown_ready:
                        failures.setdefault(controller, error)
            operation = controller.operation
            if isinstance(operation, AttemptExecutor) and operation.work_settled:
                failure = operation.last_failure
                if (failure is not None and failure.outcome is not None
                        and isinstance(failure.cause, (ExecutionStopped, ObservationGapExpired, asyncio.CancelledError))):
                    try:
                        await contain_task_exit(operation.retain_suppressed_disposition)
                    except ExecutionRefused:
                        # A selected exact report is never a suppression candidate.
                        continue
                    try:
                        await contain_task_exit(controller.settle)
                    except ControllerFailed as error:
                        if not controller.shutdown_ready:
                            failures.setdefault(controller, error)
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
            failures.setdefault(controller, error)
    return all(owner.shutdown_ready for owner in _owned_attempts(claims, lane_resources))


async def _finish_provider_lifetime(lifetime, claims, lane_resources, hello_api,
                                    loop, installed_signal_handlers, cleanup_failures, cleanup_diagnostics):
    """Keep the lifetime until original work and terminal duties permit exit.

    First failures survive later successful retirement. They affect the outward
    diagnostic after release, while only current ownership proves when to unlock.
    """
    logging = ProviderEventLogging.load()
    owner_failures = {}
    unexpected_cleanup = None
    while True:
        owners_ready = await _settle_attempts(claims, lane_resources, owner_failures)
        try:
            resource_failures = await contain_task_exit(close_server_and_services,
                lane_resources, event_logging=logging, failures=cleanup_failures,
                diagnostics=cleanup_diagnostics, hello_api=hello_api,
            )
        except (Exception, BaseExceptionGroup, asyncio.CancelledError) as error:
            if unexpected_cleanup is None:
                unexpected_cleanup = error
            resource_failures = (error,)
        if owners_ready and not resource_failures:
            remove_signal_handlers(loop, installed_signal_handlers, event_logging=logging,
                                   failures=cleanup_failures, diagnostics=cleanup_diagnostics)
            lifetime.close()
            retained = []
            observed = (*owner_failures.values(), *cleanup_failures.values(), *cleanup_diagnostics.values())
            if unexpected_cleanup is not None:
                observed = (unexpected_cleanup, *observed)
            for failure in observed:
                if all(failure is not earlier for earlier in retained):
                    retained.append(failure)
            return tuple(retained)
        # Waiting does not expire an obligation or dispatch a recovery action.
        # Retained owners reobserve only their original cleanup and I/O.
        await asyncio.sleep(10)


async def _check_api(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Verify one signed API read without announcing or activating analysis.

    This checks the mounted route, TLS trust, signing identity and read response
    topology. It does not establish START capacity or terminal delivery.
    """

    configured, credential, _credential_bytes = _load_startup_inputs(
        product, config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    https, _ca_bytes = _load_server_https_settings(configured.shared)
    settings = _prepare_api_settings(configured.shared, credential, https)
    api = ProviderAPI(
        settings.identity, settings.http.new_transport(),
        expected_topology=settings.expected_topology,
    )
    cancellation: asyncio.CancelledError | None = None
    try:
        await api.jobs(
            analysis_kind_ref=configured.lanes[0].implementation.identity.analysis_kind_ref,
            has_provider_execution_attempt=False,
            limit=1,
            cursor=None,
            owner=api,
        )
    except asyncio.CancelledError as error:
        cancellation = error
        raise
    finally:
        retirement = asyncio.create_task(contain_task_exit(api.retire, owner=api))
        try:
            try:
                await join_cleanup_task(retirement)
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
            # The join preserves cancellation even when retirement failed.
            # Inspect the settled task so its failure remains causal evidence.
            retirement.result()
        except BaseException:
            if cancellation is not None:
                raise cancellation
            raise
        if cancellation is not None:
            raise cancellation
    # Success is silent: no discovered Job or private response enters stdout.
    return 0


async def _validate_startup(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Validate mounted inputs without implementation activation or network requests."""

    # This local name owns the established structured diagnostic field rendered
    # below; debug interpolation keeps its label mechanically checked.
    configured, credential, _credential_bytes = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Preflight proves the same local trust and signing facts as runtime, but
    # deliberately leaves connection-pool ownership to runtime activation.
    trust, _ca_bytes = _load_server_https_settings(configured.shared)
    _prepare_api_settings(configured.shared, credential, trust)
    offerings = _read_configured_hello_offerings(configured)
    try:
        hello_body(
            display_name=configured.shared.hello_display_name,
            description=configured.shared.hello_description,
            analysis_offerings=offerings,
        )
    except ValueError as error:
        raise _StartupValidationError(stage="provider_hello", detail=str(error)) from None
    # Shared prerequisites precede implementation-owned reads in runtime too,
    # keeping competing-invalid-input precedence identical between commands.
    for spec in configured.lanes:
        validate_analysis_lane_startup(spec, credential)
    # A successful validation command is one completed observation. Load here,
    # after all checks, so failed preflight does not choose unused event policy.
    event_logging = ProviderEventLogging.load()
    product_id = configured.product_id
    config_schema_id = configured.config_schema_id
    event_logging.emit(
        _events.StartupValidated(
            product_id=product_id,
            config_schema_id=config_schema_id,
        )
    )
    return 0


def _read_configured_hello_offerings(configured: ConfiguredProvider) -> tuple[AnalysisOffering, ...]:
    """Read current descriptions and retain their implementation owner on refusal."""

    offerings = []
    for lane in configured.lanes:
        identity = lane.implementation.identity
        try:
            raw = _read_regular_file(
                lane.implementation.hello_description_path,
                maximum_bytes=4096,
                purpose="analysis offering description",
            )
            description = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity,
                detail="Cannot prepare provider announcement: the analysis offering description is not valid UTF-8.",
            ) from None
        except ValueError as error:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity, detail=str(error),
            ) from None
        try:
            offering = AnalysisOffering(identity.analysis_kind_ref, description)
        except ValueError as error:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity, detail=str(error),
            ) from None
        offerings.append(offering)
    return tuple(offerings)


def _prepare_api_settings(config, credential, https: HttpsSettings) -> ApiSettings:
    return ApiSettings(
        identity=SigningIdentity(config.server_a_origin, credential.credential_ref, credential.private_key),
        http=https,
        expected_topology=config.server_a_topology,
    )


def _load_startup_inputs(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> tuple[ConfiguredProvider, ProviderCredential, bytes]:
    """Load configuration and signing identity before resource acquisition."""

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
        credential, credential_bytes = _load_signing_credential(_SIGNING_CREDENTIAL_PATH)
    except (TypeError, ValueError) as error:
        # The credential parser deliberately names only structural or
        # cryptographic defects; it never renders key or identity values.
        raise _StartupValidationError(
            stage="signing_credential",
            detail=str(error),
        ) from None
    expected = config.signing_identity
    if (credential.profile, credential.provider_ref, credential.credential_ref) != (
        expected.profile, expected.provider_ref, expected.credential_ref,
    ):
        raise _StartupValidationError(
            stage="signing_identity",
            detail=(
                "mounted signing credential identity does not match provider "
                "configuration"
            ),
        )
    return config, credential, credential_bytes


def _load_server_https_settings(config: ProviderSharedPolicy) -> tuple[HttpsSettings, bytes | None]:
    """Admit shared TLS settings using the frozen runtime's existing file grant."""
    table = {
        "exchange_seconds": config.server_a_http_io_timeout_seconds,
        "retirement_seconds": config.server_a_retirement_seconds,
    }
    if config.server_a_tls_ca_certificate_path is not None:
        table["ca_file"] = str(config.server_a_tls_ca_certificate_path)

    ca_bytes = None

    def read_file(path, *, maximum_bytes, label):
        nonlocal ca_bytes
        ca_bytes = _read_regular_file(Path(path), maximum_bytes=maximum_bytes, purpose=label)
        return ca_bytes

    try:
        settings = replace(
            https_settings(table, "Server A TLS", read_file),
            proxy_socket=config.server_a_proxy_socket,
        )
        return settings, ca_bytes
    except ValueError as error:
        raise _StartupValidationError(
            stage="server_a_tls_trust",
            detail=f"{error}. {core_failure_diagnostic(error)}",
        ) from None


def _load_config(
    product: ProviderProduct,
    path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> ConfiguredProvider:
    """Read the configured file and delegate its document contract."""

    raw = _read_regular_file(path, maximum_bytes=PROVIDER_CONFIG_MAX_BYTES, purpose="provider configuration")
    configured = product.configure(raw)
    # Product decoders cannot grant more shutdown authority than deployment.
    require_shutdown_drain_limit(
        configured.shared, maximum_shutdown_drain_seconds
    )
    return configured


def _load_signing_credential(path: Path) -> tuple[ProviderCredential, bytes]:
    """Read the configured file and delegate its credential contract."""

    raw = _read_regular_file(
        path,
        maximum_bytes=MAX_CREDENTIAL_BYTES,
        purpose="provider signing credential",
    )
    return parse_provider_credential(raw), raw


def _read_regular_file(
    path: Path, *, maximum_bytes: int, purpose: str = "provider local input",
) -> bytes:
    """Read a bounded regular file without following links or blocking on devices."""

    try:
        return read_bounded_regular_file(path, maximum_bytes=maximum_bytes)
    except LocalInputSnapshotError as error:
        if error.reason is LocalInputFailureReason.TOO_LARGE:
            raise ValueError(
                f"Cannot read {purpose}: the file exceeds the {maximum_bytes}-byte limit."
            ) from None
        if error.reason is LocalInputFailureReason.NOT_REGULAR:
            raise ValueError(
                f"Cannot read {purpose}: the input is not a regular file."
            ) from None
        raise ValueError(
            f"Cannot read {purpose}: the file is unavailable or could not be read."
        ) from None


def _usage(program_name: str) -> int:
    print(
        f"usage: {program_name} "
        "((run | validate-startup | check-api) PROVIDER_TOML "
        "--maximum-shutdown-drain-seconds SECONDS | "
        "healthcheck | status)",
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


def _command_failure_event(
    command: str,
    *,
    stage: str | None = None,
    implementation_ref: str | None = None,
    analysis_kind_ref: str | None = None,
    preparation_stage: str | None = None,
    detail: str | None = None,
) -> _events.ProviderEvent:
    event_type = (
        _events.ProcessFailed
        if command == "run"
        else _events.StartupValidationFailed
    )
    return event_type(
        stage=stage,
        implementation_ref=implementation_ref,
        analysis_kind_ref=analysis_kind_ref,
        preparation_stage=preparation_stage,
        detail=detail,
    )


def main(
    product: ProviderProduct,
    argv: list[str] | None = None,
    /,
    *,
    program_name: str = "provider-product",
) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    match arguments:
        case ["provider-inputs", *input_arguments]:
            from magnet_provider.deployment_inputs import main as provider_inputs
            return provider_inputs(product, input_arguments)
        case ["healthcheck"]:
            try:
                status_value = read_provider_status(STATUS_PATH)
            except ValueError:
                return 1
            return 0 if status_value in {"ready", "degraded:hello"} else 1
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
            ("run" | "validate-startup" | "check-api") as command,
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
                case "check-api":
                    operation = partial(_check_api, product)
            try:
                return asyncio.run(
                    operation(
                        Path(config_path),
                        maximum_shutdown_drain_seconds=maximum_drain,
                    )
                )
            except ScientificRetryPolicyError as error:
                failure_event = _command_failure_event(
                    command,
                    stage="scientific_retry_policy",
                    detail=core_failure_diagnostic(error, maximum_chars=3072),
                )
            except AnalysisImplementationPreparationStartupError as error:
                failure_event = _command_failure_event(
                    command,
                    stage=error.stage,
                    implementation_ref=error.identity.implementation_ref,
                    analysis_kind_ref=error.identity.analysis_kind_ref,
                    preparation_stage=error.preparation_stage,
                    detail=error.detail,
                )
            except InvalidAnalysisRuntimeStartupError as error:
                failure_event = _command_failure_event(
                    command,
                    stage=error.stage,
                    implementation_ref=error.identity.implementation_ref,
                    analysis_kind_ref=error.identity.analysis_kind_ref,
                    detail=error.detail,
                )
            except _StartupValidationError as error:
                failure_event = _command_failure_event(
                    command,
                    stage=error.stage,
                    detail=error.detail,
                    implementation_ref=error.identity.implementation_ref if error.identity else None,
                    analysis_kind_ref=error.identity.analysis_kind_ref if error.identity else None,
                )
            except (Exception, BaseExceptionGroup) as error:
                if isinstance(error, BaseExceptionGroup) and not isinstance(error, Exception):
                    if error.subgroup(
                        lambda member: not isinstance(member, (BaseExceptionGroup, asyncio.CancelledError))
                    ) is None:
                        raise
                operation = {
                    "run": "run provider",
                    "validate-startup": "validate provider startup",
                    "check-api": "verify provider API read access",
                }[command]
                failure_event = _command_failure_event(
                    command,
                    stage="unexpected_exception",
                    detail=(
                        f"Cannot {operation}: "
                        # Keep command diagnostics under 4,096 bytes, including
                        # the operation and privacy explanation.
                        f"{core_failure_diagnostic(error, maximum_chars=3072)}. "
                        "Private exception messages and local values are omitted."
                    ),
                )
            # Command failure is observed only after the operation has ended.
            # Load once here so subtype-specific evidence and the command's
            # destination cannot see different policy snapshots.
            event_logging = ProviderEventLogging.load()
            event_logging.emit(failure_event)
            return 2
        case _:
            return _usage(program_name)
