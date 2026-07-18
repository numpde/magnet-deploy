"""Compose and own the first production provider process.

This module alone joins startup files, external clients, the E01 runner owner,
serial Job admission, observable status, signals, and bounded drain policy.
Domain parsing and one-Job lifecycle decisions remain at their existing owners.
"""

from __future__ import annotations

import asyncio
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import math
import os
from pathlib import Path
import random
import re
import signal
import stat
import sys
import tempfile
import time
import tomllib
from typing import TypeAlias

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_der_public_key,
    load_pem_private_key,
)
import httpx

from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
)
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.controller import (
    AnalysisOutputExpectation,
    AnalysisProcessorUnavailable,
    AnalysisReconciliationNeeded,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExistingInProgress,
    ExistingTerminal,
    FailReconciliationNeeded,
    FatalRunError,
    InputReadUnavailable,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InvalidStartResponseEvidence,
    ProviderAnalysisProcessor,
    ProviderProtocolFailure,
    ReconciliationEvidence,
    RunAuthority,
    RunOneDeliveryPolicy,
    SelectionNotAdmitted,
    SelectedJob,
    StaleSelection,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
    run_one,
)
from magnet_provider.e01.processor import (
    E01_ANALYSIS_KIND_REF,
    FAILURE_CODES,
    MAX_RESULT_BYTES,
    RESULT_SCHEMA_ID,
    E01AnalysisProcessor,
)
from magnet_provider.e01.runner_boot_owner import E01RunnerBootOwner
from magnet_provider.job_feed import (
    MAX_JOB_FEED_PAGE_ITEMS,
    JobFeedError,
    JobFeedExhausted,
    JobFeedPageBudgetReached,
    JobFeedUnavailable,
    traverse_job_feed,
)
from magnet_provider.interpreter import InterpreterEndpoint
from magnet_provider.openai_chat_interpreter import load_openai_chat_endpoints
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
)


_LOGGER = logging.getLogger(__name__)
_CONFIG_SCHEMA_ID = "magnet.provider.process.config.v1"
_CREDENTIAL_SCHEMA_ID = "nmr.provider.private_signing_credential.v1"
_CREDENTIAL_BINDINGS = frozenset(
    {
        ("dev", "provider:nmr-core", "credential:dev-nmr-core-ed25519"),
        ("dev", "provider:vendor-a", "credential:dev-vendor-a-ed25519"),
        ("run", "provider:nmr-core", "credential:run-nmr-core-ed25519"),
        ("run", "provider:vendor-a", "credential:run-vendor-a-ed25519"),
    }
)
_CONFIG_FIELDS = {
    "schema_id",
    "server_a",
    "run_generation",
    "feed",
    "runner",
    "interpreter",
    "shutdown",
}
_CREDENTIAL_FIELDS = frozenset(
    {
        "schema_id",
        "profile",
        "principal_ref",
        "credential_ref",
        "algorithm",
        "public_key_spki_der_b64",
        "private_key_pkcs8_pem",
    }
)
_STATUS_VALUES = frozenset(
    {
        "ready",
        "stopping",
        "unready:server_a",
        "unready:runner",
        "unready:feed_capacity",
        "unready:fatal",
        "held:attempt_in_progress",
        "held:attempt_conflict",
        "held:reconciliation",
    }
)
_STATUS_MAX_BYTES = max(len(value) for value in _STATUS_VALUES) + 1
_OPERATOR_EVENT_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_OPERATOR_FACT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_OPERATOR_FACT_VALUE = re.compile(r"[A-Za-z0-9._:@/-]{1,256}", re.ASCII)
_RECONCILIATION_OPERATOR_CLASSIFICATION = {
    StartReconciliationNeeded: ("start", "required"),
    AnalysisReconciliationNeeded: ("analysis", "required"),
    CompleteReconciliationNeeded: ("complete", "required"),
    FailReconciliationNeeded: ("fail", "required"),
    InvalidStartResponseEvidence: ("start", "invalid_response"),
    DriftingStartResponseEvidence: ("start", "drifting_response"),
    InvalidCompleteResponseEvidence: ("complete", "invalid_response"),
    DriftingCompleteResponseEvidence: ("complete", "drifting_response"),
    InvalidFailResponseEvidence: ("fail", "invalid_response"),
    DriftingFailResponseEvidence: ("fail", "drifting_response"),
}
_HoldOutcome: TypeAlias = (
    JobFeedPageBudgetReached
    | ExistingInProgress
    | StartConflict
    | ReconciliationEvidence
)
_CONFIG_MAX_BYTES = 64 * 1024
_CREDENTIAL_MAX_BYTES = 16 * 1024
_MAX_RUNNER_STARTUP_SECONDS = 45
_SIGNING_CREDENTIAL_PATH = Path(
    "/run/secrets/magnet-provider/provider.signing.private.json"
)
_INTERPRETER_CONFIG_DIRECTORY = Path(
    "/run/secrets/magnet-provider/openai-chat-completions.d"
)
_RUNNER_SOCKET_PATH = "/run/magnet/runner.sock"
_STATUS_PATH = Path("/run/magnet-provider/status")


@dataclass(frozen=True, slots=True)
class _ProcessConfig:
    server_a_origin: str
    server_a_http_timeout: float
    generation_id: str
    not_before: datetime
    not_after: datetime | None
    feed_page_size: int
    feed_maximum_pages: int
    poll_interval: float
    runner_startup_timeout: float
    runner_request_timeout: float
    interpreter_turn_timeout: float
    interpretation_timeout: float
    shutdown_drain_timeout: float


@dataclass(frozen=True, slots=True)
class _SigningCredential:
    provider_ref: str
    credential_ref: str
    private_key: Ed25519PrivateKey


_Pace = Callable[[asyncio.Event, float], Awaitable[bool]]


class _StatusPublishError(RuntimeError):
    """The sole lifecycle record could not be replaced atomically."""


class _StartupValidationError(RuntimeError):
    """One closed local startup stage failed without exposing its inputs."""

    def __init__(self, stage: str) -> None:
        if stage not in {
            "provider_config",
            "signing_credential",
            "run_authority",
            "interpreter_endpoints",
            "provider_client",
        }:
            raise ValueError("unknown startup validation stage")
        self.stage = stage
        super().__init__("provider startup validation failed")


async def _run_provider(
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Compose production owners only after all startup files validate."""

    config, credential, authority = _load_startup_authority(
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    server_http = httpx.AsyncClient(timeout=None, trust_env=False)
    interpreter_http = httpx.AsyncClient(timeout=None, trust_env=False)
    runner_owner: E01RunnerBootOwner | None = None
    provider_client: ProviderHttpClient | None = None
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for handled_signal in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(handled_signal, stop_event.set)
    try:
        endpoints, provider_client = _construct_startup_adapters(
            config,
            credential,
            server_http=server_http,
            interpreter_http=interpreter_http,
        )
        runner_owner = E01RunnerBootOwner(
            socket_path=_RUNNER_SOCKET_PATH,
            startup_timeout=config.runner_startup_timeout,
            request_timeout=config.runner_request_timeout,
        )
        processor = E01AnalysisProcessor(
            interpreter_endpoints=endpoints,
            interpretation_timeout_seconds=config.interpretation_timeout,
            generator=runner_owner,
        )
        exit_code = await _serve(
            authority=authority,
            delivery_policy=RunOneDeliveryPolicy(
                maximum_input_read_deliveries=1,
                maximum_start_deliveries=1,
                maximum_terminal_deliveries=1,
            ),
            provider_client=provider_client,
            analysis_processor=processor,
            runner_owner=runner_owner,
            server_http=server_http,
            interpreter_http=interpreter_http,
            config=config,
            status_path=_STATUS_PATH,
            stop_event=stop_event,
            pace=_paced_wait,
        )
    finally:
        for handled_signal in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(handled_signal)
        # Startup failures after client construction still close every owner.
        cleanup_results = await asyncio.gather(
            server_http.aclose(),
            interpreter_http.aclose(),
            *(() if runner_owner is None else (runner_owner.aclose(),)),
            return_exceptions=True,
        )
        if provider_client is not None:
            try:
                await provider_client.join_response_cleanup()
            except Exception:
                cleanup_results.append(RuntimeError("response cleanup failed"))
    if any(isinstance(result, BaseException) for result in cleanup_results):
        _event("cleanup_failed")
        return 1
    return exit_code


async def _validate_startup(
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Validate mounted local inputs without attaching the runner or using the network."""

    config, credential, _authority = _load_startup_authority(
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    server_http = httpx.AsyncClient(timeout=None, trust_env=False)
    interpreter_http = httpx.AsyncClient(timeout=None, trust_env=False)
    try:
        _construct_startup_adapters(
            config,
            credential,
            server_http=server_http,
            interpreter_http=interpreter_http,
        )
    finally:
        await asyncio.gather(server_http.aclose(), interpreter_http.aclose())
    return 0


def _load_startup_authority(
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> tuple[_ProcessConfig, _SigningCredential, RunAuthority]:
    """Load local files and derive the sole provider run authority."""

    try:
        config = _load_config(
            config_path,
            maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
        )
    except (TypeError, ValueError):
        raise _StartupValidationError("provider_config") from None
    try:
        credential = _load_signing_credential(_SIGNING_CREDENTIAL_PATH)
    except (TypeError, ValueError):
        raise _StartupValidationError("signing_credential") from None
    try:
        generation = RunGenerationIdentity(
            provider_ref=credential.provider_ref,
            analysis_kind_ref=E01_ANALYSIS_KIND_REF,
            generation_id=config.generation_id,
            scope=CreatedAtWindow(config.not_before, config.not_after),
        )
        authority = RunAuthority(
            generation,
            AnalysisOutputExpectation(
                RESULT_SCHEMA_ID,
                MAX_RESULT_BYTES,
                FAILURE_CODES,
            ),
        )
    except (TypeError, ValueError):
        raise _StartupValidationError("run_authority") from None
    return config, credential, authority


def _construct_startup_adapters(
    config: _ProcessConfig,
    credential: _SigningCredential,
    *,
    server_http: httpx.AsyncClient,
    interpreter_http: httpx.AsyncClient,
) -> tuple[tuple[InterpreterEndpoint, ...], ProviderHttpClient]:
    """Validate endpoint files and construct adapters without network requests."""

    try:
        endpoints = load_openai_chat_endpoints(
            _INTERPRETER_CONFIG_DIRECTORY,
            http_client=interpreter_http,
            turn_timeout_seconds=config.interpreter_turn_timeout,
        )
    except (TypeError, ValueError):
        raise _StartupValidationError("interpreter_endpoints") from None
    try:
        provider_client = ProviderHttpClient(
            http_client=server_http,
            origin=config.server_a_origin,
            credential_ref=credential.credential_ref,
            private_key=credential.private_key,
            http_io_timeout_seconds=config.server_a_http_timeout,
            clock=lambda: int(time.time()),
        )
    except (TypeError, ValueError):
        raise _StartupValidationError("provider_client") from None
    return endpoints, provider_client


async def _serve(
    *,
    authority: RunAuthority,
    delivery_policy: RunOneDeliveryPolicy,
    provider_client: ProviderHttpClient,
    analysis_processor: ProviderAnalysisProcessor,
    runner_owner: E01RunnerBootOwner,
    server_http: httpx.AsyncClient,
    interpreter_http: httpx.AsyncClient,
    config: _ProcessConfig,
    status_path: Path,
    stop_event: asyncio.Event,
    pace: _Pace,
) -> int:
    """Race admission with stop, then drain or interrupt through owners."""

    admission = asyncio.create_task(
        _admit_serially(
            authority=authority,
            delivery_policy=delivery_policy,
            provider_client=provider_client,
            analysis_processor=analysis_processor,
            page_size=config.feed_page_size,
            maximum_pages=config.feed_maximum_pages,
            poll_interval=config.poll_interval,
            status_path=status_path,
            stop_event=stop_event,
            pace=pace,
        ),
        name="provider-admission",
    )
    stop_waiter = asyncio.create_task(stop_event.wait(), name="provider-stop")
    forced = False
    try:
        done, _ = await asyncio.wait(
            (admission, stop_waiter),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stop_waiter in done:
            try:
                _publish_status(status_path, "stopping")
            except _StatusPublishError:
                _event("status_publish_failed")
                return 1
            try:
                async with asyncio.timeout(config.shutdown_drain_timeout):
                    await asyncio.shield(admission)
            except TimeoutError:
                forced = True
                _event("shutdown_forced")
                # Closing resource owners interrupts work at boundaries that
                # can still return controller evidence. Raw task cancellation
                # would bypass those typed reconciliation paths.
                await asyncio.gather(
                    server_http.aclose(),
                    interpreter_http.aclose(),
                    runner_owner.aclose(),
                    return_exceptions=True,
                )
                await _join_task(admission)
        else:
            stop_waiter.cancel()
            await _join_task(stop_waiter)
        if admission.cancelled() or admission.exception() is not None:
            _event("admission_task_failed")
            return 1
        return 1 if forced else admission.result()
    finally:
        stop_waiter.cancel()
        await _join_task(stop_waiter)
        if not admission.done():
            stop_event.set()
            await asyncio.gather(
                server_http.aclose(),
                interpreter_http.aclose(),
                runner_owner.aclose(),
                return_exceptions=True,
            )
            await _join_task(admission)


async def _admit_serially(
    *,
    authority: RunAuthority,
    delivery_policy: RunOneDeliveryPolicy,
    provider_client: ProviderHttpClient,
    analysis_processor: ProviderAnalysisProcessor,
    page_size: int,
    maximum_pages: int,
    poll_interval: float,
    status_path: Path,
    stop_event: asyncio.Event,
    pace: _Pace,
) -> int:
    """Consume complete feed traversals while admitting at most one Job."""

    try:
        if not await _wait_for_processor_ready(
            analysis_processor,
            status_path=status_path,
            stop_event=stop_event,
            poll_interval=poll_interval,
            pace=pace,
        ):
            return 0
        while not stop_event.is_set():
            traversal = traverse_job_feed(
                authority.generation,
                page_limit=page_size,
                maximum_pages=maximum_pages,
                provider_client=provider_client,
            )
            async for feed_outcome in traversal:
                if stop_event.is_set():
                    return 0
                match feed_outcome:
                    case JobFeedExhausted():
                        if await pace(stop_event, poll_interval):
                            return 0
                        break
                    case JobFeedPageBudgetReached():
                        return await _hold(status_path, feed_outcome, stop_event)
                    case JobFeedUnavailable():
                        if not await _transient(
                            status_path,
                            "unready:server_a",
                            "job_feed_unavailable",
                            stop_event,
                            poll_interval,
                            pace,
                        ):
                            return 0
                        break
                    case ProviderProtocolFailure():
                        raise FatalRunError("provider_feed_protocol_failure")
                    case SelectedJob():
                        action = await _run_selected_job(
                            feed_outcome,
                            authority=authority,
                            delivery_policy=delivery_policy,
                            provider_client=provider_client,
                            analysis_processor=analysis_processor,
                            status_path=status_path,
                            stop_event=stop_event,
                            poll_interval=poll_interval,
                            pace=pace,
                        )
                        if action is not None:
                            return action
                    case _:
                        raise FatalRunError("unexpected_job_feed_outcome")
            else:
                raise FatalRunError("job_feed_missing_terminal_fact")
        return 0
    except _StatusPublishError:
        # A second write would not repair the failed transition and could
        # overwrite the last truthful record with a state never reached.
        _event("status_publish_failed")
        return 1
    except FatalRunError as error:
        _event("fatal_run", failure_reason=error.reason)
    except JobFeedError as error:
        _event("job_feed_invalid", failure_reason=error.reason)
    except Exception:
        # Exception text and tracebacks may retain inputs or remote content.
        # Publish only the stable operator event and closed lifecycle state.
        _event("unexpected_internal_exception")
    try:
        _publish_if_running(status_path, "unready:fatal", stop_event)
    except _StatusPublishError:
        _event("status_publish_failed")
    return 1


async def _run_selected_job(
    selection: SelectedJob,
    *,
    authority: RunAuthority,
    delivery_policy: RunOneDeliveryPolicy,
    provider_client: ProviderHttpClient,
    analysis_processor: ProviderAnalysisProcessor,
    status_path: Path,
    stop_event: asyncio.Event,
    poll_interval: float,
    pace: _Pace,
) -> int | None:
    while not stop_event.is_set():
        try:
            outcome = await run_one(
                selection,
                authority=authority,
                delivery_policy=delivery_policy,
                provider_client=provider_client,
                analysis_processor=analysis_processor,
            )
        except FatalRunError as error:
            if error.reconciliation is None:
                raise
            # The controller has already removed private command/input data
            # from this evidence. Hold it here instead of collapsing a
            # mutation-ambiguous run into an unactionable fatal process.
            return await _hold(status_path, error.reconciliation, stop_event)
        match outcome:
            case (
                AttemptCompleteReceipt()
                | AttemptFailReceipt()
                | ExistingTerminal()
                | StaleSelection()
                | SelectionNotAdmitted()
            ):
                return None
            case AnalysisProcessorUnavailable():
                _publish_if_running(status_path, "unready:runner", stop_event)
                _event("runner_unavailable")
                if await pace(stop_event, poll_interval):
                    return 0
                if not await _wait_for_processor_ready(
                    analysis_processor,
                    status_path=status_path,
                    stop_event=stop_event,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
            case InputReadUnavailable() | StartNotDelivered():
                if not await _transient(
                    status_path,
                    "unready:server_a",
                    "server_a_unavailable",
                    stop_event,
                    poll_interval,
                    pace,
                ):
                    return 0
                return None
            case ExistingInProgress() | StartConflict():
                return await _hold(status_path, outcome, stop_event)
            case (
                StartReconciliationNeeded()
                | CompleteReconciliationNeeded()
                | FailReconciliationNeeded()
                | AnalysisReconciliationNeeded()
            ):
                return await _hold(status_path, outcome, stop_event)
            case _:
                raise FatalRunError("unexpected_run_outcome")
    return 0


async def _wait_for_processor_ready(
    analysis_processor: ProviderAnalysisProcessor,
    *,
    status_path: Path,
    stop_event: asyncio.Event,
    poll_interval: float,
    pace: _Pace,
) -> bool:
    """Own health-facing readiness and recovery pacing.

    ``run_one`` deliberately checks again immediately before attempt-start
    mutation because capability can disappear after this operational gate.
    """

    while not stop_event.is_set():
        try:
            processor_ready = await analysis_processor.ensure_ready()
        except Exception:
            raise FatalRunError("analysis_processor_readiness_exception") from None
        if type(processor_ready) is not bool:
            raise FatalRunError("analysis_processor_readiness_result")
        if processor_ready:
            _publish_if_running(status_path, "ready", stop_event)
            return not stop_event.is_set()
        _publish_if_running(status_path, "unready:runner", stop_event)
        _event("runner_unavailable")
        if await pace(stop_event, poll_interval):
            return False
    return False


async def _transient(
    status_path: Path,
    status: str,
    event_code: str,
    stop_event: asyncio.Event,
    poll_interval: float,
    pace: _Pace,
) -> bool:
    _publish_if_running(status_path, status, stop_event)
    _event(event_code)
    if await pace(stop_event, poll_interval):
        return False
    _publish_if_running(status_path, "ready", stop_event)
    return True


def _publish_if_running(
    path: Path,
    status_value: str,
    stop_event: asyncio.Event,
) -> None:
    """Keep draining monotonic once the process root has published stopping."""

    if not stop_event.is_set():
        _publish_status(path, status_value)


async def _hold(
    status_path: Path,
    outcome: _HoldOutcome,
    stop_event: asyncio.Event,
) -> int:
    match outcome:
        case JobFeedPageBudgetReached():
            status = "unready:feed_capacity"
            event_code = "feed_capacity_reached"
            facts = {}
        case ExistingInProgress(
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        ):
            status = "held:attempt_in_progress"
            event_code = "attempt_in_progress"
            facts = {
                "provider_attempt_key": attempt_key,
                "execution_attempt_ref": execution_attempt_ref,
            }
        case StartConflict(provider_attempt_key=attempt_key):
            status = "held:attempt_conflict"
            event_code = "attempt_conflict"
            facts = {"provider_attempt_key": attempt_key}
        case _ if (
            classification := _RECONCILIATION_OPERATOR_CLASSIFICATION.get(
                type(outcome)
            )
        ) is not None:
            status = "held:reconciliation"
            event_code = "reconciliation_required"
            facts = {
                "provider_attempt_key": outcome.provider_attempt_key,
                "reconciliation_stage": classification[0],
                "reconciliation_evidence": classification[1],
            }
            # These identifiers exist only after their corresponding lifecycle
            # phase. Each owning controller type validates them before the
            # process projects them into the operator log.
            for name in ("execution_attempt_ref", "terminal_command_sha256"):
                value = getattr(outcome, name, None)
                if value is not None:
                    facts[name] = value
            if type(outcome) in (
                CompleteReconciliationNeeded,
                FailReconciliationNeeded,
            ):
                facts["reconciliation_reason"] = outcome.reason.value
            elif type(outcome) is DriftingFailResponseEvidence:
                facts["reconciliation_reason"] = outcome.reason
        case _:
            raise FatalRunError("unexpected_hold_outcome")
    _publish_if_running(status_path, status, stop_event)
    _event(event_code, **facts)
    await stop_event.wait()
    return 1


async def _paced_wait(stop_event: asyncio.Event, interval: float) -> bool:
    delay = random.uniform(interval * 0.8, interval * 1.2)
    try:
        async with asyncio.timeout(delay):
            await stop_event.wait()
    except TimeoutError:
        return False
    return True


def _publish_status(path: Path, status_value: str) -> None:
    if status_value not in _STATUS_VALUES:
        raise ValueError("invalid provider status")
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            dir=path.parent,
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as status_file:
                descriptor = -1
                status_file.write(status_value.encode("ascii") + b"\n")
                status_file.flush()
            os.replace(temporary_name, path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
    except OSError:
        raise _StatusPublishError() from None


def _read_status(path: Path) -> str:
    raw = _read_regular_file(path, maximum_bytes=_STATUS_MAX_BYTES)
    try:
        status_value = raw[:-1].decode("ascii")
    except UnicodeError:
        raise ValueError("provider status is invalid") from None
    if not raw.endswith(b"\n") or status_value not in _STATUS_VALUES:
        raise ValueError("provider status is invalid")
    return status_value


def _load_config(
    path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> _ProcessConfig:
    """Load the closed operator-policy file without ambient defaults."""

    document = _read_toml(path, maximum_bytes=_CONFIG_MAX_BYTES)
    if set(document) != _CONFIG_FIELDS or document["schema_id"] != _CONFIG_SCHEMA_ID:
        raise ValueError("provider configuration has an invalid top-level shape")
    server_a = _table(document, "server_a", {"origin", "http_io_timeout_seconds"})
    generation = _table(
        document,
        "run_generation",
        {"id", "not_before"},
        optional_fields=frozenset({"not_after"}),
    )
    feed = _table(
        document,
        "feed",
        {"page_size", "maximum_pages", "poll_interval_seconds"},
    )
    runner = _table(
        document,
        "runner",
        {"startup_timeout_seconds", "request_timeout_seconds"},
    )
    interpreter = _table(
        document,
        "interpreter",
        {"turn_timeout_seconds", "interpretation_timeout_seconds"},
    )
    shutdown = _table(document, "shutdown", {"drain_timeout_seconds"})
    not_before = _utc_datetime(generation["not_before"], "not_before")
    not_after_value = generation.get("not_after")
    not_after = (
        None
        if not_after_value is None
        else _utc_datetime(not_after_value, "not_after")
    )
    page_size = _positive_int(feed["page_size"], "page_size")
    if page_size > MAX_JOB_FEED_PAGE_ITEMS:
        raise ValueError("page_size exceeds the provider feed contract")
    shutdown_drain_timeout = _timeout(
        shutdown["drain_timeout_seconds"],
        "shutdown drain timeout",
    )
    if shutdown_drain_timeout > maximum_shutdown_drain_seconds:
        raise ValueError(
            "provider configuration shutdown drain exceeds its deployment maximum"
        )
    runner_startup_timeout = _timeout(
        runner["startup_timeout_seconds"],
        "runner startup timeout",
    )
    if runner_startup_timeout > _MAX_RUNNER_STARTUP_SECONDS:
        raise ValueError(
            "provider configuration runner startup timeout exceeds its "
            "provider maximum"
        )
    return _ProcessConfig(
        server_a_origin=_text(server_a["origin"], "origin"),
        server_a_http_timeout=_timeout(
            server_a["http_io_timeout_seconds"],
            "server_a timeout",
        ),
        generation_id=_text(generation["id"], "generation id"),
        not_before=not_before,
        not_after=not_after,
        feed_page_size=page_size,
        feed_maximum_pages=_positive_int(feed["maximum_pages"], "maximum_pages"),
        poll_interval=_timeout(feed["poll_interval_seconds"], "poll interval"),
        runner_startup_timeout=runner_startup_timeout,
        runner_request_timeout=_timeout(
            runner["request_timeout_seconds"],
            "runner request timeout",
        ),
        interpreter_turn_timeout=_timeout(
            interpreter["turn_timeout_seconds"],
            "interpreter turn timeout",
        ),
        interpretation_timeout=_timeout(
            interpreter["interpretation_timeout_seconds"],
            "interpretation timeout",
        ),
        shutdown_drain_timeout=shutdown_drain_timeout,
    )


def _load_signing_credential(path: Path) -> _SigningCredential:
    """Return identity and private key only after cryptographic coherence."""

    raw = _read_regular_file(path, maximum_bytes=_CREDENTIAL_MAX_BYTES)
    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise ValueError("signing credential must end with one newline")
    try:
        document = parse_canonical_json_bytes(raw[:-1])
    except CanonicalJsonDecodeError:
        raise ValueError("signing credential is not canonical JSON") from None
    if type(document) is not dict or set(document) != _CREDENTIAL_FIELDS:
        raise ValueError("signing credential has an invalid shape")
    profile = document["profile"]
    provider_ref = document["principal_ref"]
    credential_ref = document["credential_ref"]
    if any(
        type(value) is not str
        for value in (profile, provider_ref, credential_ref)
    ):
        raise ValueError("signing credential identity has an invalid type")
    binding = (profile, provider_ref, credential_ref)
    if (
        document["schema_id"] != _CREDENTIAL_SCHEMA_ID
        or document["algorithm"] != "ed25519"
        or binding not in _CREDENTIAL_BINDINGS
    ):
        raise ValueError("signing credential identity is not supported")
    encoded_public_key = document["public_key_spki_der_b64"]
    private_key_text = document["private_key_pkcs8_pem"]
    if type(encoded_public_key) is not str or type(private_key_text) is not str:
        raise ValueError("signing credential key material has an invalid type")
    try:
        public_der = b64decode(encoded_public_key, validate=True)
        if b64encode(public_der).decode("ascii") != encoded_public_key:
            raise ValueError
        public_key = load_der_public_key(public_der)
        private_key = load_pem_private_key(
            private_key_text.encode("ascii"),
            password=None,
        )
    except (TypeError, UnicodeError, UnsupportedAlgorithm, ValueError):
        raise ValueError("signing credential key material is invalid") from None
    if not isinstance(public_key, Ed25519PublicKey) or not isinstance(
        private_key,
        Ed25519PrivateKey,
    ):
        raise ValueError("signing credential must contain Ed25519 keys")
    if private_key.public_key().public_bytes(
        Encoding.DER,
        PublicFormat.SubjectPublicKeyInfo,
    ) != public_der:
        raise ValueError("signing credential keys do not match")
    return _SigningCredential(
        provider_ref=provider_ref,
        credential_ref=credential_ref,
        private_key=private_key,
    )


def _read_toml(path: Path, *, maximum_bytes: int) -> dict[str, object]:
    raw = _read_regular_file(path, maximum_bytes=maximum_bytes)
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("provider configuration is not valid TOML") from None
    if type(document) is not dict:
        raise ValueError("provider configuration must be a table")
    return document


def _read_regular_file(path: Path, *, maximum_bytes: int) -> bytes:
    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError
        with os.fdopen(descriptor, "rb") as file:
            descriptor = -1
            raw = file.read(maximum_bytes + 1)
    except (OSError, ValueError):
        raise ValueError("provider startup file is unreadable") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > maximum_bytes:
        raise ValueError("provider startup file is too large")
    return raw


def _table(
    document: dict[str, object],
    name: str,
    fields: set[str],
    *,
    optional_fields: frozenset[str] = frozenset(),
) -> dict[str, object]:
    value = document[name]
    actual_fields = set(value) if type(value) is dict else set()
    if (
        type(value) is not dict
        or not fields.issubset(actual_fields)
        or not actual_fields.issubset(fields | optional_fields)
    ):
        raise ValueError(f"provider configuration {name} has an invalid shape")
    return value


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"provider configuration {name} is invalid")
    return value


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"provider configuration {name} is invalid")
    return value


def _timeout(value: object, name: str) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"provider configuration {name} is invalid")
    return float(value)


def _utc_datetime(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise ValueError(f"provider configuration {name} must be UTC")
    return value


async def _join_task(task: asyncio.Task[object]) -> None:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break


def _event(code: str, **facts: str) -> None:
    """Render bounded, injection-safe tokens into Docker's message-only log."""

    if _OPERATOR_EVENT_CODE.fullmatch(code) is None or any(
        _OPERATOR_FACT_NAME.fullmatch(name) is None
        or type(value) is not str
        or _OPERATOR_FACT_VALUE.fullmatch(value) is None
        for name, value in facts.items()
    ):
        raise ValueError("operator event facts must be bounded safe tokens")
    parts = [f"provider_event={code}"]
    parts.extend(f"{name}={value}" for name, value in facts.items())
    _LOGGER.info("%s", " ".join(parts))


def _usage() -> int:
    print(
        "usage: python -m magnet_provider.provider_process "
        "((run | validate-startup) PROVIDER_TOML "
        "--maximum-shutdown-drain-seconds SECONDS | healthcheck | status)",
        file=sys.stderr,
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    match arguments:
        case ["healthcheck"]:
            try:
                status_value = _read_status(_STATUS_PATH)
            except ValueError:
                return 1
            return 0 if status_value == "ready" else 1
        case ["status"]:
            try:
                status_value = _read_status(_STATUS_PATH)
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
                return _usage()
            if not math.isfinite(maximum_drain) or maximum_drain <= 0:
                return _usage()
            logging.basicConfig(
                level=logging.INFO,
                format="%(levelname)s %(message)s",
            )
            match command:
                case "run":
                    operation = _run_provider
                    failure_event = "process_failed"
                case "validate-startup":
                    operation = _validate_startup
                    failure_event = "startup_validation_failed"
            try:
                return asyncio.run(
                    operation(
                        Path(config_path),
                        maximum_shutdown_drain_seconds=maximum_drain,
                    )
                )
            except _StartupValidationError as error:
                _event(failure_event, startup_stage=error.stage)
                return 2
            except Exception:
                _event(failure_event)
                return 2
        case _:
            return _usage()


if __name__ == "__main__":
    raise SystemExit(main())
