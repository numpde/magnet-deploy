"""Compose and own the production provider process.

This module joins startup files, shared external clients, lane services, status
projection, signals, bounded drain, and ordered parent cleanup. It composes
continual Attempt reconciliation beside lane activation and serial admission.
"""

from __future__ import annotations

import asyncio
from functools import partial
import logging
import math
from pathlib import Path
import re
import signal
import ssl
import sys
import time

import httpx

import magnet_provider.provider_attempt_recovery as _attempt_recovery
from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError, DurableTerminalClient
from magnet_provider.terminal_delivery import deliver_terminal_command
from magnet_provider.terminal_reconciliation import reconcile_terminal_command
from magnet_provider.terminal_conditions import publish_terminal_condition
import magnet_provider.provider_events as _events
from magnet_provider.diagnostic_text import exception_diagnostic
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.run_outcome import (
    is_terminal_delivery_uncertainty, is_terminal_reconciliation_evidence,
    is_authoritative_terminal_outcome, FatalRunError,
)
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
    finalize_provider,
    join_cleanup_task,
)
from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.provider_hello import (
    MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
    PreparedProviderHello,
    ProviderHelloAnalysisOffering,
    ProviderHelloError,
    ProviderHelloRejected,
    ProviderHelloUnavailable,
    prepare_provider_hello,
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
from magnet_provider.startup_documents import (
    PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
    ProviderSigningCredential,
    parse_provider_signing_credential,
)
_OPERATOR_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
PROVIDER_CONFIG_MAX_BYTES = 64 * 1024
_CA_CERTIFICATE_MAX_BYTES = 64 * 1024
_SIGNING_CREDENTIAL_PATH = Path(
    "/run/secrets/magnet-provider/provider.signing.private.json"
)
_LOG_FORMAT = "%(levelname)s %(message)s"
# A corrected API catalog should become visible without waiting for the hourly
# directory heartbeat. This caps only retries of a verified rejected hello.
_HELLO_REJECTION_RETRY_MAX_SECONDS = 60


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


async def _publish_provider_hello(
    pace: ProviderPace,
    *,
    configured: ConfiguredProvider,
    provider_ref: str,
    provider_client: ProviderHttpClient,
    stop_event: asyncio.Event,
    status_board: ProviderStatusBoard,
) -> int:
    """Publish the current product presentation until process shutdown."""

    require_provider_pace(pace)
    if not isinstance(stop_event, asyncio.Event):
        raise TypeError("provider hello stop event is invalid")
    interval = configured.shared.hello_publication_interval_seconds
    while not stop_event.is_set():
        command = _prepare_configured_provider_hello(configured, provider_ref)
        try:
            outcome = await provider_client.publish_hello(command)
        except ProviderHelloRejected:
            status_board.set_hello_rejected(True)
            interval = min(interval, _HELLO_REJECTION_RETRY_MAX_SECONDS)
            ProviderEventLogging.load().emit(_events.ProviderHelloRejected(
                analysis_kind_refs=tuple(
                    lane.implementation.identity.analysis_kind_ref
                    for lane in configured.lanes
                ),
                retry_interval_seconds=str(interval),
                description=(
                    "Cannot publish the complete provider announcement: the API "
                    "returned resource_not_found. Analysis lanes continue using "
                    "their independent feed and Attempt authorization. The "
                    "complete configured announcement will be retried."
                ),
            ))
        else:
            # A transport outage does not clear an observed rejection. Only an
            # identity-bound successful receipt confirms publication recovery.
            event_logging = ProviderEventLogging.load()
            if type(outcome) is ProviderHelloUnavailable:
                event_logging.emit(_events.ProviderHelloUnavailable())
            else:
                status_board.set_hello_rejected(False)
                interval = configured.shared.hello_publication_interval_seconds
                event_logging.emit(
                    _events.ProviderHelloPublished(accepted_at=outcome)
                )
        if await call_provider_pace(
            pace,
            stop_event,
            interval,
        ):
            return 0
    return 0


async def _run_provider_lifecycle(
    pace: ProviderPace,
    *,
    configured: ConfiguredProvider,
    credential: ProviderSigningCredential,
    provider_client: ProviderHttpClient,
    services: tuple[AnalysisLaneService, ...],
    status_board: ProviderStatusBoard,
    forced_shutdown: asyncio.Event,
    terminal_outbox: TerminalOutbox | None = None,
) -> int:
    """Run reconciliation and lane work under one shared ownership authority."""

    attempt_ownership = _attempt_recovery.ProviderAttemptOwnership(
        retained=(terminal_outbox.retains if terminal_outbox is not None else lambda _key: False)
    )
    if terminal_outbox is not None:
        provider_client = DurableTerminalClient(provider_client, terminal_outbox)
        records = terminal_outbox.records()
        for key, _command, _state in records:
            attempt_ownership.claim(key)
        for key, command, state in records:
            if state == "held":
                await publish_terminal_condition(provider_client, key, command, "held")
                raise TerminalOutboxError("Startup work admission is stopped. " + terminal_outbox.describe(key))
            async def retry():
                return not await call_provider_pace(pace, status_board.stop_event, configured.shared.attempt_reconciliation.poll_interval_seconds)
            if state == "reconciling":
                await reconcile_terminal_command(command, provider_attempt_key=key,
                                                 provider_client=provider_client, wait_before_read=retry)
                if status_board.stop_event.is_set():
                    return 0
                raise TerminalOutboxError("Startup work admission is stopped. " + terminal_outbox.describe(key))
            outcome = await deliver_terminal_command(
                command, event_logging=ProviderEventLogging.load(),
                provider_attempt_key=key, provider_client=provider_client,
                wait_before_redelivery=retry,
            )
            if (is_terminal_delivery_uncertainty(outcome)
                    or is_terminal_reconciliation_evidence(outcome)):
                ProviderEventLogging.load().emit(_events.TerminalReportRetained(description=
                    "Startup terminal recovery stopped without admitting work. "
                    "Automatic retries are stopped in this process; restart resumes only the retained command's permitted recovery. "
                    "Provider ops must restore service access before restarting. " + terminal_outbox.describe(key)))
                return 0 if status_board.stop_event.is_set() else 1
            if not is_authoritative_terminal_outcome(outcome):
                raise FatalRunError("startup_terminal_delivery_outcome")
            attempt_ownership.release(key)


    return await run_process_operations(
        pace,
        operations=(
            (
                "attempt-reconciliation",
                partial(
                    _attempt_recovery.reconcile_provider_attempts,
                    policy=configured.shared.attempt_reconciliation,
                    attempt_ownership=attempt_ownership,
                    provider_client=provider_client,
                    status_board=status_board,
                ),
            ),
            *tuple(
                (
                    service.identity.implementation_ref,
                    partial(
                        service.run,
                        credential=credential,
                        provider_client=provider_client,
                        status_board=status_board,
                        forced_shutdown=forced_shutdown,
                        attempt_ownership=attempt_ownership,
                    ),
                )
                for service in services
            ),
        ),
        stop_event=status_board.stop_event,
    )


async def _run_provider(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
    terminal_outbox_directory: Path = Path("/var/lib/magnet-provider/terminal"),
) -> int:
    """Load process authority and run continual provider work."""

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
    terminal_outbox = TerminalOutbox(
        terminal_outbox_directory,
        binding=configured.shared.server_a_origin + "|" + credential.identity.provider_ref,
    )
    try:
        server_http = _open_server_http_client(server_tls_trust)
    except BaseException:
        terminal_outbox.close()
        raise
    provider_client: ProviderHttpClient | None = None
    services: list[AnalysisLaneService] = []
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
    cleanup_failures: set[CleanupFailureKey] = set()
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
            services.append(AnalysisLaneService(spec))
        operations = (
            (
                "provider-lifecycle",
                partial(
                    _run_provider_lifecycle,
                    configured=configured,
                    credential=credential,
                    provider_client=provider_client,
                    services=tuple(services),
                    status_board=status_board,
                    forced_shutdown=forced_shutdown,
                    terminal_outbox=terminal_outbox,
                ),
            ),
            (
                "hello",
                partial(
                    _publish_provider_hello,
                    configured=configured,
                    provider_ref=credential.identity.provider_ref,
                    provider_client=provider_client,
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
                close_server_and_services(
                    server_http,
                    tuple(services),
                    event_logging=event_logging,
                    failures=cleanup_failures,
                    interrupt_runtime=True,
                ),
                name="provider-forced-cleanup",
            )
            await join_cleanup_task(cleanup)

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
    finally:
        # Repeated signals remain idempotent stop requests. External task
        # cancellation waits for owned cleanup; Docker's outer stop fence owns
        # hard preemption if a cleanup operation never returns.
        finalizer = asyncio.create_task(
            finalize_provider(
                server_http,
                provider_client,
                tuple(services),
                loop,
                tuple(installed_signal_handlers),
                cleanup_failures,
            ),
            name="provider-final-cleanup",
        )
        try:
            await join_cleanup_task(finalizer)
        finally:
            terminal_outbox.close()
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
    configured, credential = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Preflight proves the same local trust and signing facts as runtime, but
    # deliberately leaves connection-pool ownership to runtime activation.
    _load_server_tls_trust(configured.shared)
    _prepare_provider_http_profile(configured.shared, credential)
    _prepare_configured_provider_hello(
        configured,
        credential.identity.provider_ref,
    )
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


def _prepare_configured_provider_hello(
    configured: ConfiguredProvider,
    provider_ref: str,
) -> PreparedProviderHello:
    """Read the current presentation in configured lane order."""

    offerings = []
    for lane in configured.lanes:
        identity = lane.implementation.identity
        try:
            raw = _read_regular_file(
                lane.implementation.hello_description_path,
                maximum_bytes=4 * MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
                purpose="analysis offering description",
            )
        except ValueError as error:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity, detail=str(error),
            ) from None
        try:
            description = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity,
                detail="Cannot prepare provider announcement: the analysis offering description is not valid UTF-8.",
            ) from None
        try:
            offerings.append(ProviderHelloAnalysisOffering(
                identity.analysis_kind_ref, description,
            ))
        except ProviderHelloError as error:
            raise _StartupValidationError(
                stage="provider_hello", identity=identity,
                detail=error.detail or "Cannot prepare provider announcement: the analysis offering violates its presentation contract.",
            ) from None
    try:
        return prepare_provider_hello(
            provider_ref=provider_ref,
            display_name=configured.shared.hello_display_name,
            description=configured.shared.hello_description,
            analysis_offerings=tuple(offerings),
        )
    except ProviderHelloError as error:
        raise _StartupValidationError(
            stage="provider_hello",
            detail=error.detail or "Cannot prepare provider announcement: the presentation violates its local contract.",
        ) from None


def _load_startup_inputs(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> tuple[ConfiguredProvider, ProviderSigningCredential]:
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
        credential = _load_signing_credential(_SIGNING_CREDENTIAL_PATH)
    except (TypeError, ValueError) as error:
        # The credential parser deliberately names only structural or
        # cryptographic defects; it never renders key or identity values.
        raise _StartupValidationError(
            stage="signing_credential",
            detail=str(error),
        ) from None
    if credential.identity != config.signing_identity:
        raise _StartupValidationError(
            stage="signing_identity",
            detail=(
                "mounted signing credential identity does not match provider "
                "configuration"
            ),
        )
    return config, credential


def _prepare_provider_http_profile(
    config: ProviderSharedPolicy,
    credential: ProviderSigningCredential,
) -> ProviderHttpProfile:
    """Validate signed Server A channel facts without acquiring a transport."""

    try:
        return ProviderHttpProfile(
            origin=config.server_a_origin,
            credential_ref=credential.identity.credential_ref,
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
                purpose="Server A TLS CA certificate",
            )
        except ValueError as error:
            raise _StartupValidationError(
                stage="server_a_tls_trust",
                detail=str(error),
            ) from None
        try:
            certificate = raw.decode("ascii")
        except UnicodeDecodeError:
            raise _StartupValidationError(
                stage="server_a_tls_trust",
                detail="Cannot load Server A TLS trust: the CA certificate is not ASCII-encoded PEM text.",
            ) from None
        try:
            verify = ssl.create_default_context(cadata=certificate)
        except ssl.SSLError as error:
            reason = getattr(error, "reason", None)
            if type(reason) is not str or re.fullmatch(r"[A-Z0-9_]{1,80}", reason) is None:
                reason = "certificate_parse_failed"
            raise _StartupValidationError(
                stage="server_a_tls_trust",
                detail=f"Cannot load Server A TLS trust: OpenSSL rejected the CA certificate ({reason}).",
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


def _inspect_config_identity(product: ProviderProduct, path: Path) -> int:
    """Inspect with the installed product's rules, without activating runtimes."""

    phase = "local_file"
    try:
        raw = _read_regular_file(
            path, maximum_bytes=PROVIDER_CONFIG_MAX_BYTES,
            purpose="provider configuration",
        )
        phase = "product_policy"
        identity = product.configure(raw).signing_identity
    except (TypeError, ValueError) as error:
        # Only the mechanical reader owns a reviewed input-free explanation.
        # A decoder's TypeError/ValueError may reproduce its private document.
        if phase == "local_file":
            detail = str(error)
        else:
            detail = (
                "Product configuration validation failed. "
                f"{exception_diagnostic(error, include_messages=False, maximum_chars=4096)}. "
                "Exception messages and local values are omitted because they may contain private inputs."
            )
        print(
            f"Cannot inspect signing identity for product {product.product_id}: "
            f"{detail} No identity was returned.",
            file=sys.stderr,
        )
        return 2
    except Exception as error:
        print(
            f"Cannot inspect signing identity for product {product.product_id}: "
            f"unexpected failure during {phase}: "
            f"{exception_diagnostic(error, include_messages=False, maximum_chars=4096)}. "
            "Exception messages and local values are omitted because they may contain private inputs. "
            "No identity was returned.",
            file=sys.stderr,
        )
        return 1
    print(f"{identity.profile}\t{identity.provider_ref}\t{identity.credential_ref}")
    return 0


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


def _load_signing_credential(path: Path) -> ProviderSigningCredential:
    """Read the configured file and delegate its credential contract."""

    raw = _read_regular_file(
        path,
        maximum_bytes=PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
        purpose="provider signing credential",
    )
    return parse_provider_signing_credential(raw)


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
        "((run | validate-startup) PROVIDER_TOML "
        "--maximum-shutdown-drain-seconds SECONDS | "
        "inspect-config-identity PROVIDER_TOML | journal-archive-closed OPTIONS | healthcheck | status)",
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
        case ["journal-archive-closed", *archive_arguments]:
            # The archive module imports startup helpers here; defer its import
            # until dispatch to avoid a module-initialization cycle.
            from magnet_provider.journal_archive import main as archive_journal
            return archive_journal(product, archive_arguments)
        case ["inspect-config-identity", config_path]:
            return _inspect_config_identity(product, Path(config_path))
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
            except Exception as error:
                operation = "run provider" if command == "run" else "validate provider startup"
                failure_event = _command_failure_event(
                    command,
                    stage="unexpected_exception",
                    detail=(
                        f"Cannot {operation}: "
                        # Keep command diagnostics under 4,096 bytes, including
                        # the operation and privacy explanation.
                        f"{exception_diagnostic(error, include_messages=False, maximum_chars=3072)}. "
                        "Exception messages and local values are omitted because they may contain private inputs."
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
