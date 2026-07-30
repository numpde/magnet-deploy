"""Compose and own the production provider process.

This module joins startup files, external clients, one selected analysis runtime,
serial Job admission, observable status, signals, and bounded drain policy.
The controller retains one-Job lifecycle decisions, while model-specific input
and execution remain behind the processor. The exact terminal command retained
by the dedicated store is this process's only local recovery record; durable
Job and Attempt state remains API-owned.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
import logging
import math
import os
from pathlib import Path
import random
import re
import signal
import ssl
import sys
import tempfile
import time
from typing import cast, NoReturn, TypeAlias, TypeVar

import httpx

from magnet_provider.analysis_implementation import (
    BoundAnalysisImplementation,
    AnalysisImplementationIdentity,
    NamedAnalysisRuntimeOwner,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeCleanupError,
)
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptComplete,
    PreparedAttemptFail,
)
from magnet_provider.analysis_implementation_definition import (
    AnalysisImplementationPreparationError,
    AnalysisImplementationDefinition,
    PreparedAnalysisRuntime,
)
from magnet_provider.analysis_lane import (
    AnalysisLanePace as _Pace,
    AnalysisLaneSpec,
    AnalysisLaneStatusBoard,
)
from magnet_provider.controller import (
    AnalysisFailurePolicy,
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
    JobCancelled,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InvalidStartResponseEvidence,
    ProviderProtocolFailure,
    ReconciliationEvidence,
    RunAuthority,
    SelectionNotAdmitted,
    SelectedJob,
    StaleSelection,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
    TerminalReconciliationReason,
    deliver_retained_terminal_intent,
    run_one,
)
from magnet_provider.job_feed import (
    JobFeedError,
    JobFeedExhausted,
    JobFeedPageBudgetReached,
    JobFeedUnavailable,
    traverse_job_feed,
)
from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.provider_hello import (
    MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
    PreparedProviderHello,
    ProviderHelloAnalysisOffering,
    ProviderHelloUnavailable,
    prepare_provider_hello,
)
from magnet_provider.provider_policy import (
    AnalysisLanePolicy,
    ProviderSharedPolicy,
    require_shutdown_drain_limit,
)
from magnet_provider.provider_product import (
    ProviderExecutionPlan,
    ProviderProduct,
    require_product_execution_plan,
)
from magnet_provider.protocol_values import render_api_utc_timestamp
from magnet_provider.startup_documents import (
    PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES,
    ProviderSigningCredential,
    parse_provider_signing_credential,
)
from magnet_provider.run_generation import RunGenerationIdentity
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentRecoveryStore,
    TerminalIntentUnavailable,
)


# Product entry points delegate here; an explicit identity keeps production on
# the same package-owned logger exercised by direct imports.
_LOGGER = logging.getLogger("magnet_provider.provider_process")
_TERMINAL_INTENT_DIRECTORY = Path("/var/lib/magnet-provider")
_HOLD_STATUS_PRECEDENCE = (
    "held:reconciliation",
    "held:attempt_conflict",
    "held:attempt_in_progress",
    "unready:feed_capacity",
)
_LANE_STATUS_PRECEDENCE = _HOLD_STATUS_PRECEDENCE + (
    "unready:terminal_redelivery",
    "unready:runner",
    "unready:server_a",
    "unready:analysis",
)
_STATUS_VALUES = frozenset(
    (*_LANE_STATUS_PRECEDENCE, "ready", "stopping", "unready:fatal")
)
_STATUS_MAX_BYTES = max(len(value) for value in _STATUS_VALUES) + 1
_OPERATOR_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_OPERATOR_FACT_VALUE = re.compile(r"[A-Za-z0-9._:@/-]{1,256}", re.ASCII)
_HoldOutcome: TypeAlias = (
    JobFeedPageBudgetReached
    | ExistingInProgress
    | StartConflict
    | ReconciliationEvidence
)
_CONFIG_MAX_BYTES = 64 * 1024
_ANALYSIS_FAILURE_POLICY_MAX_BYTES = 16 * 1024
_CA_CERTIFICATE_MAX_BYTES = 64 * 1024
_SIGNING_CREDENTIAL_PATH = Path(
    "/run/secrets/magnet-provider/provider.signing.private.json"
)
_STATUS_PATH = Path("/run/magnet-provider/status")
_LOG_FORMAT = "%(levelname)s %(message)s"


_OperationResult = TypeVar("_OperationResult")
_CleanupFailureKey = tuple[str | None, str | None, str]
_ProcessOperation = Callable[[_Pace], Awaitable[_OperationResult]]


class _StatusPublishError(RuntimeError):
    """The sole lifecycle record could not be replaced atomically."""


@dataclass(slots=True)
class _AnalysisLaneStatusFacts:
    runner_ready: bool | None = None
    feed_available: bool = False
    attempt_observation_available: bool = True
    analysis_available: bool = True
    terminal_redelivery: bool = False
    hold_status: str | None = None


@dataclass(slots=True)
class _ProviderStatusBoard:
    path: Path
    implementation_refs: tuple[str, ...]
    stop_event: asyncio.Event
    _last_status: str | None = field(init=False, default=None)
    _fatal: bool = field(init=False, default=False)
    _stopping: bool = field(init=False, default=False)
    _facts: dict[str, _AnalysisLaneStatusFacts] = field(init=False)

    def __post_init__(self) -> None:
        self._facts = {
            ref: _AnalysisLaneStatusFacts() for ref in self.implementation_refs
        }

    def set_runner_ready(self, implementation_ref: str, ready: bool, /) -> None:
        self._require_boolean(ready)
        self._lane(implementation_ref).runner_ready = ready
        self._publish_projection()

    def set_feed_available(self, implementation_ref: str, available: bool, /) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).feed_available = available
        self._publish_projection()

    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).attempt_observation_available = available
        self._publish_projection()

    def set_analysis_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).analysis_available = available
        self._publish_projection()

    def set_terminal_redelivery(
        self, implementation_ref: str, active: bool, /
    ) -> None:
        self._require_boolean(active)
        facts = self._lane(implementation_ref)
        if facts.terminal_redelivery is active:
            return
        facts.terminal_redelivery = active
        self._publish_projection()

    def revalidate_runner_after_terminal(self, implementation_ref: str, /) -> None:
        facts = self._lane(implementation_ref)
        facts.terminal_redelivery = False
        facts.attempt_observation_available = True
        facts.analysis_available = True
        facts.runner_ready = False
        self._publish_projection()

    def set_hold(self, *, implementation_ref: str, status: str) -> None:
        if status not in _HOLD_STATUS_PRECEDENCE:
            raise ValueError("invalid provider hold status")
        self._lane(implementation_ref).hold_status = status
        self._publish_projection()

    def publish_fatal(self) -> None:
        if not self.stop_event.is_set() and not self._stopping:
            self._fatal = True
            self._publish_projection()

    def publish_stopping(self) -> None:
        if not self._stopping:
            self._publish("stopping")
            self._stopping = True

    def _publish(self, status: str) -> None:
        if status == self._last_status:
            return
        _publish_status(self.path, status)
        self._last_status = status

    def _publish_projection(self) -> None:
        if self.stop_event.is_set() or self._stopping:
            return
        status = self._project()
        if status is not None:
            self._publish(status)

    def _project(self) -> str | None:
        if self._fatal:
            return "unready:fatal"
        statuses = tuple(self._lane_status(ref) for ref in self.implementation_refs)
        if len(statuses) == 1 and statuses[0] == "unready:runner":
            only_facts = self._facts[self.implementation_refs[0]]
            if only_facts.runner_ready is None:
                return None
        for candidate in _LANE_STATUS_PRECEDENCE:
            if candidate in statuses:
                return candidate
        if statuses and all(status == "ready" for status in statuses):
            return "ready"
        return None

    def _lane_status(self, implementation_ref: str) -> str | None:
        facts = self._lane(implementation_ref)
        if facts.hold_status is not None:
            return facts.hold_status
        if facts.terminal_redelivery:
            return "unready:terminal_redelivery"
        if facts.runner_ready is not True:
            return "unready:runner"
        if not facts.feed_available or not facts.attempt_observation_available:
            return "unready:server_a" if facts.runner_ready else None
        if not facts.analysis_available:
            return "unready:analysis"
        return "ready" if facts.runner_ready else None

    def _lane(self, implementation_ref: str) -> _AnalysisLaneStatusFacts:
        return self._facts[implementation_ref]

    @staticmethod
    def _require_boolean(value: object) -> None:
        if type(value) is not bool:
            raise TypeError("status availability fact must be an exact bool")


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


class _TerminalRetryCutoff(RuntimeError):
    """Forced shutdown cut off delivery or retirement after durable retention."""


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


class _AnalysisImplementationPreparationStartupError(_StartupValidationError):
    """Retain safe binding evidence with the implementation that owns it."""

    def __init__(
        self,
        identity: AnalysisImplementationIdentity,
        error: AnalysisImplementationPreparationError,
    ) -> None:
        self.identity = identity
        self.preparation_stage = error.stage
        super().__init__(
            stage="analysis_implementation_preparation",
            detail=error.reason,
        )


class _InvalidAnalysisRuntimeOwnerStartupError(_StartupValidationError):
    """Attribute an invalid live runtime to its static implementation."""

    def __init__(self, identity: AnalysisImplementationIdentity) -> None:
        self.identity = identity
        super().__init__(
            stage="analysis_implementation",
            detail="invalid_runtime_owner",
        )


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
    facts = {"operation": operation}
    if reason is not None:
        facts["reason"] = reason
    if identity is not None and resource_name is not None:
        facts.update(_implementation_cleanup_facts(identity, resource_name))
    event_logging.cleanup_failed(_render_event("cleanup_failed", **facts))


def _implementation_cleanup_facts(
    identity: AnalysisImplementationIdentity,
    resource_name: str,
) -> dict[str, str]:
    return {
        "implementation_ref": identity.implementation_ref,
        "analysis_kind_ref": identity.analysis_kind_ref,
        "runner_ref": identity.runner_ref,
        "resource_name": resource_name,
    }


def _close_terminal_intent_stores(
    stores: tuple[tuple[AnalysisImplementationIdentity, FileTerminalIntentStore], ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    for identity, store in reversed(stores):
        _close_terminal_intent_store(
            identity,
            store,
            event_logging=event_logging,
            failures=failures,
        )


def _close_terminal_intent_store(
    identity: AnalysisImplementationIdentity,
    store: FileTerminalIntentStore,
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
) -> None:
    try:
        store.close()
    except TerminalIntentError as error:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="terminal_intent_store_close",
            reason=error.reason,
            identity=identity,
            resource_name="terminal_intent_store",
        )
    except Exception:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="terminal_intent_store_close",
            identity=identity,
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
    owner: NamedAnalysisRuntimeOwner,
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
                identity=owner.identity,
                resource_name="runtime",
            )
    except Exception:
        _report_cleanup_failure(
            failures,
            event_logging=event_logging,
            operation="analysis_runtime_close",
            identity=owner.identity,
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
    runtime_owners: tuple[NamedAnalysisRuntimeOwner | None, ...],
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
        runtime_owners,
        event_logging=event_logging,
        failures=failures,
        interrupt_runtime=interrupt_runtime,
    )


async def _close_analysis_runtimes(
    runtime_owners: tuple[NamedAnalysisRuntimeOwner | None, ...],
    *,
    event_logging: ProviderEventLogging,
    failures: set[_CleanupFailureKey],
    interrupt_runtime: bool,
) -> None:
    """Start every child cleanup before waiting for any one child to finish."""

    async with asyncio.TaskGroup() as tasks:
        for runtime_owner in runtime_owners:
            if runtime_owner is None:
                continue
            tasks.create_task(
                _attempt_runtime_cleanup(
                    runtime_owner,
                    (
                        runtime_owner.interrupt()
                        if interrupt_runtime
                        else runtime_owner.aclose()
                    ),
                    event_logging=event_logging,
                    failures=failures,
                ),
                name=f"provider-runtime-cleanup:{runtime_owner.identity.implementation_ref}",
            )


@dataclass(slots=True)
class _AnalysisRuntimeBinding:
    spec: AnalysisLaneSpec
    credential: ProviderSigningCredential
    runtime_owner: NamedAnalysisRuntimeOwner | None = field(init=False, default=None)

    def bind(self) -> BoundAnalysisImplementation:
        prepared, authority = _prepare_lane_binding(
            self.spec,
            self.credential,
        )
        owner = self._activate(prepared)
        return _bind_analysis_implementation(authority, owner)

    def _activate(
        self,
        prepared: PreparedAnalysisRuntime,
    ) -> NamedAnalysisRuntimeOwner:
        """Retain ownership before preparation can acquire partial resources."""

        identity = self.spec.implementation.definition.identity
        # One activation attempt spans construction and resource preparation.
        # Use one policy snapshot for either failure boundary.
        event_logging = ProviderEventLogging.load()
        try:
            runtime = prepared.construct_runtime()
        except Exception:
            _report_implementation_activation_failure(
                identity,
                reason="runtime_construction_failed",
                event_logging=event_logging,
            )
            raise
        try:
            owner = NamedAnalysisRuntimeOwner(identity, runtime)
        except TypeError:
            raise _InvalidAnalysisRuntimeOwnerStartupError(identity) from None
        self.runtime_owner = owner
        try:
            prepared.prepare_runtime(runtime)
        except Exception:
            # The published owner closes any resources acquired before failure.
            _report_implementation_activation_failure(
                identity,
                reason="resource_preparation_failed",
                event_logging=event_logging,
            )
            raise
        return owner


@dataclass(frozen=True, slots=True)
class _AnalysisLaneResources:
    """Keep one lane's runtime binding paired with its terminal-intent store."""

    binding: _AnalysisRuntimeBinding
    terminal_intents: FileTerminalIntentStore

    @property
    def identity(self) -> AnalysisImplementationIdentity:
        return self.binding.spec.implementation.definition.identity


async def _run_analysis_lane(
    pace: _Pace,
    *,
    binding: _AnalysisRuntimeBinding,
    provider_client: ProviderHttpClient,
    terminal_intents: FileTerminalIntentStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
) -> int:
    """Recover one lane before binding and serving its live runtime."""

    spec = binding.spec
    stop_event = status_board.stop_event
    # Retained API work does not require new-analysis authority or model
    # resources. Retire that older obligation before invoking the binder.
    recovery_exit = await _recover_terminal_intent(
        identity=spec.implementation.definition.identity,
        terminal_intents=terminal_intents,
        provider_client=provider_client,
        status_board=status_board,
        forced_shutdown=forced_shutdown,
        poll_interval=spec.policy.operational_poll_interval_seconds,
        pace=pace,
    )
    if recovery_exit is not None:
        return recovery_exit
    status_board.set_terminal_redelivery(
        spec.implementation.definition.identity.implementation_ref,
        False,
    )
    # A signal can race the empty/reconciled result. Do not bind the model once
    # shutdown has become observable.
    if stop_event.is_set():
        return 0

    return await _admit_serially(
        implementation=binding.bind(),
        policy=spec.policy,
        provider_client=provider_client,
        terminal_intents=terminal_intents,
        status_board=status_board,
        forced_shutdown=forced_shutdown,
        pace=pace,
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
            event_logging.provider_hello_unavailable(
                "provider_event=provider_hello_unavailable"
            )
        else:
            event_logging.provider_hello_published(
                "provider_event=provider_hello_published "
                f"accepted_at={render_api_utc_timestamp(outcome)}"
            )
        if await pace(stop_event, policy.hello_publication_interval_seconds):
            return 0
    return 0


async def _finalize_provider(
    server_http: httpx.AsyncClient,
    provider_client: ProviderHttpClient | None,
    resources: tuple[_AnalysisLaneResources, ...],
    loop: asyncio.AbstractEventLoop,
    installed_signal_handlers: tuple[signal.Signals, ...],
    failures: set[_CleanupFailureKey],
) -> None:
    """Close process-owned resources under one final-cleanup policy snapshot."""

    event_logging = ProviderEventLogging.load()
    await _close_server_and_implementations(
        server_http,
        tuple(item.binding.runtime_owner for item in resources),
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
    if resources:
        _close_terminal_intent_stores(
            tuple((item.identity, item.terminal_intents) for item in resources),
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

    plan, credential = _load_startup_inputs(
        product,
        config_path,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    # Prove every local Server A fact before opening the connection pool, so a
    # configuration failure has no live transport that must be unwound.
    server_tls_trust = _load_server_tls_trust(plan.shared)
    provider_http_profile = _prepare_provider_http_profile(plan.shared, credential)
    server_http = _open_server_http_client(server_tls_trust)
    provider_client: ProviderHttpClient | None = None
    resources: list[_AnalysisLaneResources] = []
    stop_event = asyncio.Event()
    status_board = _ProviderStatusBoard(
        _STATUS_PATH,
        tuple(item.definition.identity.implementation_ref for item in product.implementations),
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
        for spec in plan.lanes:
            resources.append(
                _AnalysisLaneResources(
                    _AnalysisRuntimeBinding(spec, credential),
                    FileTerminalIntentStore(
                        _TERMINAL_INTENT_DIRECTORY
                        / spec.implementation.definition.terminal_state_slot,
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
                        _run_analysis_lane,
                        binding=item.binding,
                        terminal_intents=item.terminal_intents,
                        provider_client=provider_client,
                        status_board=status_board,
                        forced_shutdown=forced_shutdown,
                    ),
                )
                for item in resources
            ),
            (
                "hello",
                partial(
                    _publish_provider_hello,
                    product=product,
                    policy=plan.shared,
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
                    tuple(item.binding.runtime_owner for item in resources),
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
                    plan.shared.shutdown_drain_timeout_seconds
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
                tuple(resources),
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


def _bind_analysis_implementation(
    authority: RunAuthority,
    runtime_owner: NamedAnalysisRuntimeOwner,
) -> BoundAnalysisImplementation:
    try:
        return BoundAnalysisImplementation(authority, runtime_owner)
    except (TypeError, ValueError):
        raise _InvalidAnalysisRuntimeOwnerStartupError(
            runtime_owner.identity,
        ) from None


def _prepare_analysis_implementation(
    spec: AnalysisLaneSpec,
) -> PreparedAnalysisRuntime:
    definition = spec.implementation.definition
    try:
        return spec.implementation.prepare()
    except AnalysisImplementationPreparationError as error:
        raise _AnalysisImplementationPreparationStartupError(
            definition.identity,
            error,
        ) from None


async def _validate_startup(
    product: ProviderProduct,
    config_path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> int:
    """Validate mounted inputs without implementation activation or network requests."""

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
        _prepare_lane_binding(spec, credential)
    # A successful validation command is one completed observation. Load here,
    # after all checks, so failed preflight does not choose unused event policy.
    event_logging = ProviderEventLogging.load()
    event_logging.startup_validated(
        "provider_event=startup_validated "
        f"product_id={product.product_id} "
        f"config_schema_id={plan.config_schema_id}"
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
                implementation.definition.identity.analysis_kind_ref
            ),
            description=_read_regular_file(
                implementation.definition.hello_description_path,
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
) -> tuple[ProviderExecutionPlan, ProviderSigningCredential]:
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


def _prepare_lane_binding(
    spec: AnalysisLaneSpec,
    credential: ProviderSigningCredential,
) -> tuple[PreparedAnalysisRuntime, RunAuthority]:
    """Validate one binding and authority without acquiring runtime resources."""

    definition = spec.implementation.definition
    failure_policy = _load_failure_policy(definition)
    prepared = _prepare_analysis_implementation(spec)
    authority = _construct_run_authority(
        definition, spec.policy, credential, failure_policy
    )
    return prepared, authority


def _load_failure_policy(
    definition: AnalysisImplementationDefinition,
) -> AnalysisFailurePolicy:
    try:
        raw = _read_regular_file(
            definition.failure_policy_path,
            maximum_bytes=_ANALYSIS_FAILURE_POLICY_MAX_BYTES,
        )
    except ValueError:
        error = AnalysisImplementationPreparationError(
            stage="failure_policy",
            reason="input_unavailable",
        )
        raise _AnalysisImplementationPreparationStartupError(
            definition.identity, error
        ) from None
    try:
        return definition.parse_failure_policy(raw)
    except AnalysisImplementationPreparationError as error:
        # Bindings own semantic interpretation. Generic code accepts only
        # their reviewed codes; arbitrary parser text remains a fatal defect.
        raise _AnalysisImplementationPreparationStartupError(
            definition.identity,
            error,
        ) from None


def _construct_run_authority(
    definition: AnalysisImplementationDefinition,
    policy: AnalysisLanePolicy,
    credential: ProviderSigningCredential,
    failure_policy: AnalysisFailurePolicy,
) -> RunAuthority:
    generation = RunGenerationIdentity(
        provider_ref=credential.provider_ref,
        analysis_kind_ref=definition.identity.analysis_kind_ref,
        generation_id=policy.generation_id,
        scope=policy.generation_scope,
    )
    return RunAuthority(
        generation=generation,
        result_schema_id=definition.result_schema_id,
        maximum_result_bytes=definition.maximum_result_bytes,
        failure_policy=failure_policy,
    )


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
    status_board: AnalysisLaneStatusBoard,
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
            except _StatusPublishError:
                event_logging.status_publish_failed(
                    _render_event("status_publish_failed")
                )
                raise _ProcessOperationFailed from None
            drain = asyncio.timeout(shutdown_drain_timeout)
            try:
                async with drain:
                    # Drain waits for termination only. Classify the task's
                    # result below through the same process-failure boundary.
                    await asyncio.wait((operation_task,))
            except TimeoutError:
                event_logging.shutdown_forced(_render_event("shutdown_forced"))
                cutoff_event.set()
                try:
                    await force_close()
                finally:
                    await _join_task(operation_task)
                raise _ProcessOperationFailed from None
        operation_error = None if operation_task.cancelled() else operation_task.exception()
        if operation_task.cancelled() or operation_error is not None:
            event_logging.provider_operations_failed(
                _render_event("provider_operations_failed")
            )
            try:
                status_board.publish_fatal()
            except _StatusPublishError:
                event_logging.status_publish_failed(
                    _render_event("status_publish_failed")
                )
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


async def _admit_serially(
    *,
    implementation: BoundAnalysisImplementation,
    provider_client: ProviderHttpClient,
    terminal_intents: TerminalIntentRecoveryStore,
    policy: AnalysisLanePolicy,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: _Pace,
) -> int:
    """Consume complete feed traversals while admitting at most one Job."""

    stop_event = status_board.stop_event
    poll_interval = policy.operational_poll_interval_seconds
    awaiting_feed_recovery = True
    # Traverse Jobs with prior provider attempts once so current-generation
    # keys replay or are admitted before steady never-attempted polling.
    # Only a clean exhaustion proves it is safe to switch views.
    has_provider_execution_attempt = True
    first_traversal = True
    while not stop_event.is_set():
        # Loading precedes this traversal's effects. Its failure therefore
        # propagates naturally, while every failure after it uses this exact
        # policy snapshot instead of reloading or falling back to stale policy.
        traversal_event_logging = ProviderEventLogging.load()
        try:
            if first_traversal:
                first_traversal = False
                if not await _wait_for_processor_ready(
                    implementation,
                    event_logging=traversal_event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
            traversal = traverse_job_feed(
                implementation.authority.generation,
                has_provider_execution_attempt=has_provider_execution_attempt,
                page_limit=policy.feed_page_size,
                maximum_pages=policy.feed_maximum_pages,
                provider_client=provider_client,
            )
            is_first_feed_outcome = True
            async for feed_outcome in traversal:
                if stop_event.is_set():
                    return 0
                if (
                    is_first_feed_outcome
                    and awaiting_feed_recovery
                    and type(feed_outcome) in {JobFeedExhausted, SelectedJob}
                ):
                    # A fresh feed result is the process root's single readiness
                    # recovery fact. Controller calls may recover sooner, but
                    # they do not acquire a second health-publication seam.
                    status_board.set_feed_available(
                        implementation.identity.implementation_ref, True
                    )
                    awaiting_feed_recovery = False
                is_first_feed_outcome = False
                match feed_outcome:
                    case JobFeedExhausted():
                        if awaiting_feed_recovery:
                            # The selected-Job path already paced this outage.
                            # Start a fresh traversal now so only a new provider API
                            # response can restore readiness.
                            break
                        if has_provider_execution_attempt:
                            has_provider_execution_attempt = False
                            break
                        if await pace(stop_event, poll_interval):
                            return 0
                        break
                    case JobFeedPageBudgetReached():
                        return await _hold(
                            status_board,
                            feed_outcome,
                            identity=implementation.identity,
                            event_logging=traversal_event_logging,
                        )
                    case JobFeedUnavailable():
                        if not awaiting_feed_recovery:
                            status_board.set_feed_available(
                                implementation.identity.implementation_ref, False
                            )
                        awaiting_feed_recovery = True
                        traversal_event_logging.job_feed_unavailable(
                            _render_event("job_feed_unavailable")
                        )
                        if await pace(stop_event, poll_interval):
                            return 0
                        break
                    case ProviderProtocolFailure(reason=reason):
                        raise FatalRunError(
                            f"provider_feed_protocol_failure:{reason.value}"
                        )
                    case SelectedJob():
                        action = await _run_selected_job(
                            feed_outcome,
                            implementation=implementation,
                            provider_client=provider_client,
                            terminal_intents=terminal_intents,
                            status_board=status_board,
                            forced_shutdown=forced_shutdown,
                            policy=policy,
                            pace=pace,
                        )
                        if type(action) in {
                            InputReadUnavailable,
                            StartNotDelivered,
                        }:
                            awaiting_feed_recovery = True
                        elif action is not None:
                            return action
                    case _:
                        raise FatalRunError("unexpected_job_feed_outcome")
            else:
                raise FatalRunError("job_feed_missing_terminal_fact")
        except _StatusPublishError:
            # A second write would not repair the failed transition and could
            # overwrite the last truthful record with a state never reached.
            traversal_event_logging.status_publish_failed(
                _render_event("status_publish_failed")
            )
            return 1
        except FatalRunError as error:
            traversal_event_logging.fatal_run(
                _render_event("fatal_run", failure_reason=error.reason)
            )
        except JobFeedError as error:
            traversal_event_logging.job_feed_invalid(
                _render_event(
                    "job_feed_invalid",
                    failure_reason=error.reason,
                )
            )
        except Exception:
            # Exception text and tracebacks may retain inputs or remote content.
            # Publish only the stable operator event and closed lifecycle state.
            traversal_event_logging.unexpected_internal_exception(
                _render_event("unexpected_internal_exception")
            )
        else:
            continue
        try:
            status_board.publish_fatal()
        except _StatusPublishError:
            traversal_event_logging.status_publish_failed(
                _render_event("status_publish_failed")
            )
        return 1
    return 0


async def _recover_terminal_intent(
    *,
    identity: AnalysisImplementationIdentity,
    terminal_intents: TerminalIntentRecoveryStore,
    provider_client: ProviderHttpClient,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    poll_interval: float,
    pace: _Pace,
) -> int | None:
    """Retire one durable terminal obligation before any new admission."""

    stop_event = status_board.stop_event
    if stop_event.is_set():
        return 0
    # One recovery pass and any redelivery it discovers share one policy
    # snapshot. Choose it after the no-effect stop boundary and carry it into
    # the shared delivery operation instead of reloading there midstream.
    event_logging = ProviderEventLogging.load()
    reported_store_failure_phases: set[str] = set()
    terminal_redelivery_status_published = False

    def publish_terminal_redelivery_unready() -> None:
        nonlocal terminal_redelivery_status_published
        if terminal_redelivery_status_published:
            return
        status_board.set_terminal_redelivery(identity.implementation_ref, True)
        terminal_redelivery_status_published = True

    def report_store_unavailable(
        phase: str,
        error: TerminalIntentUnavailable,
    ) -> None:
        if phase not in reported_store_failure_phases:
            event_logging.terminal_intent_store_unavailable(
                _render_event(
                    "terminal_intent_store_unavailable",
                    operation=error.operation,
                    reason=error.reason,
                )
            )
            reported_store_failure_phases.add(phase)
        publish_terminal_redelivery_unready()

    while True:
        try:
            terminal_intents.acquire_runtime_ownership()
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("claim", error)
            if await pace(stop_event, poll_interval):
                return 0
        except TerminalIntentError as error:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"terminal_intent_{error.operation}_{error.reason}",
            )
    while True:
        try:
            intent = terminal_intents.load()
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("load", error)
            if await pace(stop_event, poll_interval):
                return 0
        except TerminalIntentError as error:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"terminal_intent_{error.operation}_{error.reason}",
            )
    if reported_store_failure_phases:
        event_logging.terminal_intent_store_recovered(
            _render_event("terminal_intent_store_recovered")
        )
    if intent is None:
        return None
    if stop_event.is_set():
        # Loading is pre-effect. A stop observed at this boundary leaves the
        # durable command untouched rather than beginning a new HTTP mutation.
        return 0
    event_logging.terminal_intent_recovered(
        _render_event(
            "terminal_intent_recovered",
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    publish_terminal_redelivery_unready()

    async def wait_after_durable_terminal_retry() -> bool:
        # Once delivery starts, graceful shutdown gives the exact durable
        # command its configured drain window. The process owner closes the
        # HTTP authority at the deadline; the retained command then remains
        # safe for the successor to replay.
        if await pace(None, poll_interval):
            raise _TerminalRetryCutoff
        return True

    async def wait_before_retirement_retry(
        store_unavailability: TerminalIntentUnavailable,
    ) -> bool:
        report_store_unavailable("retirement", store_unavailability)
        return await wait_after_durable_terminal_retry()

    try:
        outcome = await deliver_retained_terminal_intent(
            intent,
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_client=provider_client,
            # The record proves the command, not whether a predecessor sent it
            # before exiting. Preserve that uncertainty until Server A returns
            # command-bound authoritative state.
            prior_delivery_commit_possible=True,
            wait_before_redelivery=wait_after_durable_terminal_retry,
            wait_before_retirement_retry=wait_before_retirement_retry,
        )
    except _TerminalRetryCutoff:
        return 1
    except FatalRunError as error:
        if (
            forced_shutdown.is_set()
            and _terminal_intent_matches_replayable_reconciliation(
                intent,
                error.reconciliation,
                job_ref=intent.job_ref,
            )
        ):
            return 1
        if error.reconciliation is None:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=error.reason,
            )
        return await _hold(
            status_board,
            error.reconciliation,
            identity=identity,
            event_logging=event_logging,
        )
    if type(outcome) in (
        CompleteReconciliationNeeded,
        FailReconciliationNeeded,
    ):
        return await _hold(
            status_board,
            outcome,
            identity=identity,
            event_logging=event_logging,
        )
    if type(outcome) not in (AttemptCompleteReceipt, AttemptFailReceipt, JobCancelled):
        raise FatalRunError("terminal_intent_recovery_outcome")
    event_logging.terminal_intent_retired(
        _render_event(
            "terminal_intent_retired",
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    return None


def _terminal_recovery_failed(
    status_board: AnalysisLaneStatusBoard,
    *,
    event_logging: ProviderEventLogging,
    reason: str,
) -> int:
    """Publish the closed local cause before startup cleanup removes context."""

    event_logging.fatal_run(_render_event("fatal_run", failure_reason=reason))
    try:
        status_board.publish_fatal()
    except _StatusPublishError:
        event_logging.status_publish_failed(_render_event("status_publish_failed"))
    return 1


@dataclass(slots=True)
class _SelectedJobControl:
    """Own process callbacks for one Job.

    Callback failures remain here until ``run_one`` releases its resources and
    returns the reconciliation evidence that must accompany the failure.
    """

    identity: AnalysisImplementationIdentity
    event_logging: ProviderEventLogging
    status_board: AnalysisLaneStatusBoard
    policy: AnalysisLanePolicy
    pace: _Pace
    terminal_retry_error: Exception | None = field(init=False, default=None)
    operation_control_error: Exception | None = field(init=False, default=None)
    _announced_terminal_retry_events: set[str] = field(
        init=False, default_factory=set
    )
    _attempt_observation_unready: bool = field(init=False, default=False)
    _analysis_unready: bool = field(init=False, default=False)
    _analysis_retry_count: int = field(init=False, default=0)
    _next_analysis_retry_interval: float = field(init=False)

    def __post_init__(self) -> None:
        self._next_analysis_retry_interval = (
            self.policy.analysis_unavailable_initial_retry_interval_seconds
        )

    def _retain_operation_control_error(self, error: Exception) -> None:
        if self.operation_control_error is None:
            self.operation_control_error = error

    async def report_attempt_observation_availability(
        self, available: bool
    ) -> bool:
        try:
            if not available and not self._attempt_observation_unready:
                self._attempt_observation_unready = True
                self.event_logging.attempt_observation_unavailable(
                    _render_event("attempt_observation_unavailable")
                )
            elif available and self._attempt_observation_unready:
                self._attempt_observation_unready = False
                self.event_logging.attempt_observation_recovered(
                    _render_event("attempt_observation_recovered")
                )
            self.status_board.set_attempt_observation_available(
                self.identity.implementation_ref, available
            )
            return True
        except Exception as error:
            # Let the controller join analysis and observation before this
            # process root propagates its own status-publication failure.
            self._retain_operation_control_error(error)
            return False

    async def report_analysis_availability(self, available: bool) -> bool:
        try:
            if not available and not self._analysis_unready:
                self._analysis_unready = True
                self.event_logging.analysis_unavailable(
                    _render_event(
                        "analysis_unavailable",
                        **_implementation_event_facts(self.identity),
                    )
                )
            elif available and self._analysis_unready:
                self._analysis_unready = False
                self.event_logging.analysis_recovered(
                    _render_event(
                        "analysis_recovered",
                        retry_count=str(self._analysis_retry_count),
                        **_implementation_event_facts(self.identity),
                    )
                )
            self.status_board.set_analysis_available(
                self.identity.implementation_ref, available
            )
            return True
        except Exception as error:
            self._retain_operation_control_error(error)
            # Once the processor has recovered, preserve its completed outcome.
            # The process root propagates this operational failure after
            # run_one has performed the authoritative terminal operation.
            return available

    async def wait_before_analysis_retry(self) -> bool:
        try:
            self._analysis_retry_count += 1
            interval = self._next_analysis_retry_interval
            self._next_analysis_retry_interval = min(
                self.policy.analysis_unavailable_maximum_retry_interval_seconds,
                interval * 2,
            )
            return not await self.pace(None, interval)
        except Exception as error:
            self._retain_operation_control_error(error)
            return False

    async def wait_before_attempt_observation(self) -> bool:
        try:
            # None makes this a delay, not a stop-aware admission wait. An
            # already-started Attempt remains owned throughout graceful drain.
            return not await self.pace(
                None, self.policy.operational_poll_interval_seconds
            )
        except Exception as error:
            # Pacing is process-owned control. Do not let an adapter failure
            # cross the controller boundary disguised as processor failure.
            self._retain_operation_control_error(error)
            return False

    def _announce_terminal_retry(
        self,
        event_code: str,
        destination: Callable[[str], None],
        **facts: str,
    ) -> None:
        if event_code in self._announced_terminal_retry_events:
            return
        first_retry_event = not self._announced_terminal_retry_events
        destination(_render_event(event_code, **facts))
        self._announced_terminal_retry_events.add(event_code)
        if first_retry_event:
            self.status_board.set_terminal_redelivery(
                self.identity.implementation_ref, True
            )

    async def wait_before_terminal_retention_retry(
        self, store_unavailability: TerminalIntentUnavailable
    ) -> bool:
        try:
            self._announce_terminal_retry(
                "terminal_retention_unavailable",
                self.event_logging.terminal_retention_unavailable,
                operation=store_unavailability.operation,
                reason=store_unavailability.reason,
            )
            # Before retention, no durable command exists for a successor.
            # Declining the retry lets the controller preserve that exact fact
            # in reconciliation rather than pretend replay is possible.
            return not await self.pace(
                None, self.policy.operational_poll_interval_seconds
            )
        except Exception as error:
            # Let run_one release its input and exact terminal command before
            # the process root propagates its own status/pacing failure.
            self.terminal_retry_error = error
            return False

    async def wait_before_terminal_retirement_retry(
        self, store_unavailability: TerminalIntentUnavailable
    ) -> bool:
        try:
            self._announce_terminal_retry(
                "terminal_retirement_unavailable",
                self.event_logging.terminal_retirement_unavailable,
                operation=store_unavailability.operation,
                reason=store_unavailability.reason,
            )
            # The exact command is already durable. A forced cutoff can leave
            # it for startup recovery without weakening delivery evidence.
            if await self.pace(
                None, self.policy.operational_poll_interval_seconds
            ):
                raise _TerminalRetryCutoff
            return True
        except _TerminalRetryCutoff:
            raise
        except Exception as error:
            # Let run_one classify and detach its private frame first. The
            # durable command remains intact for startup recovery.
            self.terminal_retry_error = error
            return False

    async def wait_before_terminal_redelivery(self) -> bool:
        try:
            self._announce_terminal_retry(
                "terminal_delivery_unavailable",
                self.event_logging.terminal_delivery_unavailable,
            )
            if await self.pace(
                None, self.policy.operational_poll_interval_seconds
            ):
                raise _TerminalRetryCutoff
            return True
        except _TerminalRetryCutoff:
            raise
        except Exception as error:
            # Let run_one classify and detach its private frame first. The
            # durable command remains intact for startup recovery.
            self.terminal_retry_error = error
            return False


async def _run_selected_job(
    selection: SelectedJob,
    *,
    implementation: BoundAnalysisImplementation,
    provider_client: ProviderHttpClient,
    terminal_intents: TerminalIntentRecoveryStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    policy: AnalysisLanePolicy,
    pace: _Pace,
) -> int | None | InputReadUnavailable | StartNotDelivered:
    """Own process status and pacing around one controller lifecycle.

    ``run_one`` retains mutation ordering and reconciliation authority. These
    callbacks expose dependency availability and retry delays to the process
    root without letting operational control failures masquerade as analysis
    outcomes. ``None`` resumes admission. ``InputReadUnavailable`` or
    ``StartNotDelivered`` returns to feed traversal after publishing API
    unavailability; an integer ends the process operation.
    """

    identity = implementation.identity
    stop_event = status_board.stop_event
    poll_interval = policy.operational_poll_interval_seconds
    # One selected Job is one lifecycle observation. Controller events and
    # process-side availability, retry, and readiness events share this snapshot.
    event_logging = ProviderEventLogging.load()
    control = _SelectedJobControl(
        identity=identity,
        event_logging=event_logging,
        status_board=status_board,
        policy=policy,
        pace=pace,
    )

    while not stop_event.is_set():
        try:
            outcome = await run_one(
                selection,
                event_logging=event_logging,
                implementation_ref=identity.implementation_ref,
                authority=implementation.authority,
                provider_client=provider_client,
                analysis_processor=implementation.processor,
                terminal_intents=terminal_intents,
                report_attempt_observation_availability=(
                    control.report_attempt_observation_availability
                ),
                wait_before_attempt_observation=(
                    control.wait_before_attempt_observation
                ),
                report_analysis_availability=(
                    control.report_analysis_availability
                ),
                wait_before_analysis_retry=control.wait_before_analysis_retry,
                maximum_cancellation_observation_gap_seconds=(
                    policy.maximum_cancellation_observation_gap_seconds
                ),
                wait_before_terminal_retention_retry=(
                    control.wait_before_terminal_retention_retry
                ),
                wait_before_terminal_redelivery=(
                    control.wait_before_terminal_redelivery
                ),
                wait_before_terminal_retirement_retry=(
                    control.wait_before_terminal_retirement_retry
                ),
            )
        except _TerminalRetryCutoff:
            return 1
        except FatalRunError as error:
            if (
                forced_shutdown.is_set()
                and _retains_exact_replayable_terminal_reconciliation(
                    terminal_intents,
                    error.reconciliation,
                    event_logging=event_logging,
                    job_ref=selection.input_facts.job_ref,
                )
            ):
                return 1
            if control.terminal_retry_error is not None:
                if error.reconciliation is not None:
                    _report_hold(
                        error.reconciliation,
                        identity=identity,
                        event_logging=event_logging,
                    )
                raise control.terminal_retry_error
            if error.reconciliation is None:
                raise
            if control.operation_control_error is not None:
                _report_hold(
                    error.reconciliation,
                    identity=identity,
                    event_logging=event_logging,
                )
                raise control.operation_control_error
            # The controller has already removed private command/input data
            # from this evidence. Hold it here instead of collapsing a
            # mutation-ambiguous run into an unactionable fatal process.
            return await _hold(
                status_board,
                error.reconciliation,
                identity=identity,
                event_logging=event_logging,
            )
        if control.terminal_retry_error is not None:
            if type(outcome) not in {
                CompleteReconciliationNeeded,
                FailReconciliationNeeded,
            }:
                raise FatalRunError("terminal_retry_outcome")
            _report_hold(
                outcome,
                identity=identity,
                event_logging=event_logging,
            )
            raise control.terminal_retry_error
        if control.operation_control_error is not None:
            if type(outcome) in {
                AnalysisReconciliationNeeded,
                CompleteReconciliationNeeded,
                FailReconciliationNeeded,
            }:
                _report_hold(
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            raise control.operation_control_error
        match outcome:
            case AttemptCompleteReceipt() | AttemptFailReceipt() | JobCancelled():
                if type(outcome) is JobCancelled:
                    event_logging.job_cancelled(
                        _render_event(
                            "job_cancelled",
                            provider_attempt_key=outcome.provider_attempt_key,
                            execution_attempt_ref=outcome.execution_attempt_ref,
                        )
                    )
                # A terminal operation may retire processor availability. Withdraw
                # ready before revalidation; restore the independently known
                # Server A status only after the processor is available.
                status_board.revalidate_runner_after_terminal(identity.implementation_ref)
                if not await _wait_for_processor_ready(
                    implementation,
                    event_logging=event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
                return None
            case StaleSelection():
                return None
            case ExistingTerminal(start_receipt=receipt):
                event_logging.attempt_terminal_replayed(
                    _render_event(
                        "attempt_terminal_replayed",
                        job_ref=selection.input_facts.job_ref,
                        provider_attempt_key=receipt.provider_attempt_key,
                        execution_attempt_ref=receipt.execution_attempt_ref,
                        disposition=receipt.disposition.value,
                        started_at=render_api_utc_timestamp(receipt.started_at),
                    )
                )
                return None
            case SelectionNotAdmitted():
                return None
            case AnalysisProcessorUnavailable():
                if not await _wait_for_processor_ready(
                    implementation,
                    event_logging=event_logging,
                    starts_unavailable=True,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
            case InputReadUnavailable() | StartNotDelivered():
                status_board.set_feed_available(
                    identity.implementation_ref,
                    False,
                )
                event_logging.server_a_unavailable(
                    _render_event("server_a_unavailable")
                )
                if await pace(stop_event, poll_interval):
                    return 0
                return outcome
            case ExistingInProgress() | StartConflict():
                return await _hold(
                    status_board,
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            case (
                StartReconciliationNeeded()
                | CompleteReconciliationNeeded()
                | FailReconciliationNeeded()
                | AnalysisReconciliationNeeded()
            ):
                return await _hold(
                    status_board,
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            case _:
                raise FatalRunError("unexpected_run_outcome")
    return 0


async def _wait_for_processor_ready(
    implementation: BoundAnalysisImplementation,
    *,
    event_logging: ProviderEventLogging,
    starts_unavailable: bool,
    status_board: AnalysisLaneStatusBoard,
    poll_interval: float,
    pace: _Pace,
) -> bool:
    """Own health-facing readiness and recovery pacing.

    The status board preserves independently known dependency degradation and
    suppresses same-state replacements.
    ``run_one`` still checks immediately before attempt-start mutation because
    implementation can become unavailable after this operational gate.
    When a caller has already observed unavailability, this campaign publishes
    that fact before beginning its paced readiness probes.
    """

    stop_event = status_board.stop_event
    if not starts_unavailable and stop_event.is_set():
        return False
    unavailability_reported = False

    def publish_unavailable() -> None:
        nonlocal unavailability_reported
        status_board.set_runner_ready(
            implementation.identity.implementation_ref, False
        )
        if unavailability_reported:
            return
        event_logging.runner_unavailable(
            _render_event(
                "runner_unavailable",
                **_runner_event_facts(implementation.identity),
            )
        )
        unavailability_reported = True

    if starts_unavailable:
        publish_unavailable()
        if await pace(stop_event, poll_interval):
            return False
    while not stop_event.is_set():
        try:
            processor_ready = await implementation.processor.ensure_ready()
        except Exception:
            raise FatalRunError("analysis_processor_readiness_exception") from None
        if type(processor_ready) is not bool:
            raise FatalRunError("analysis_processor_readiness_result")
        if stop_event.is_set():
            return False
        if processor_ready:
            status_board.set_runner_ready(
                implementation.identity.implementation_ref, True
            )
            return True
        publish_unavailable()
        if await pace(stop_event, poll_interval):
            return False
    return False


def _reconciliation_operator_facts(
    outcome: ReconciliationEvidence,
) -> dict[str, str]:
    """Project only the bounded facts owned by the operator event surface.

    Validated response objects and private ``FatalRunError`` details are
    deliberately excluded. An added evidence type must choose its projection
    here before the process can report it.
    """

    protocol_failure_reason: ProviderProtocolFailureReason | None = None
    match outcome:
        case StartReconciliationNeeded(
            provider_attempt_key=attempt_key,
            protocol_failure_reason=protocol_failure_reason,
        ) if type(outcome) is StartReconciliationNeeded:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "start",
                "reconciliation_evidence": "required",
            }
        case AnalysisReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        ) if type(outcome) is AnalysisReconciliationNeeded:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "analysis",
                "reconciliation_evidence": "required",
                "execution_attempt_ref": execution_attempt_ref,
                "reconciliation_reason": reason.value,
            }
        case CompleteReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
            protocol_failure_reason=protocol_failure_reason,
        ) if type(outcome) is CompleteReconciliationNeeded:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "complete",
                "reconciliation_evidence": "required",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason.value,
            }
        case FailReconciliationNeeded(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
            protocol_failure_reason=protocol_failure_reason,
        ) if type(outcome) is FailReconciliationNeeded:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "fail",
                "reconciliation_evidence": "required",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason.value,
            }
        case InvalidStartResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
        ) if type(outcome) is InvalidStartResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "start",
                "reconciliation_evidence": "invalid_response",
                "reconciliation_reason": reason,
            }
        case DriftingStartResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
        ) if type(outcome) is DriftingStartResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "start",
                "reconciliation_evidence": "drifting_response",
                "reconciliation_reason": reason,
            }
        case InvalidCompleteResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        ) if type(outcome) is InvalidCompleteResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "complete",
                "reconciliation_evidence": "invalid_response",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason,
            }
        case DriftingCompleteResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        ) if type(outcome) is DriftingCompleteResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "complete",
                "reconciliation_evidence": "drifting_response",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason,
            }
        case InvalidFailResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        ) if type(outcome) is InvalidFailResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "fail",
                "reconciliation_evidence": "invalid_response",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason,
            }
        case DriftingFailResponseEvidence(
            reason=reason,
            provider_attempt_key=attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=terminal_command_sha256,
        ) if type(outcome) is DriftingFailResponseEvidence:
            facts = {
                "provider_attempt_key": attempt_key,
                "reconciliation_stage": "fail",
                "reconciliation_evidence": "drifting_response",
                "execution_attempt_ref": execution_attempt_ref,
                "terminal_command_sha256": terminal_command_sha256,
                "reconciliation_reason": reason,
            }
        case _:
            raise FatalRunError("unexpected_reconciliation_evidence")
    if protocol_failure_reason is not None:
        # Only this closed enum crosses the operator boundary; arbitrary remote
        # response or exception text remains private.
        facts["protocol_failure_reason"] = protocol_failure_reason.value
    return facts


def _report_hold(
    outcome: _HoldOutcome,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> str:
    """Report one closed hold fact and return its health-facing status."""

    match outcome:
        case JobFeedPageBudgetReached(
            has_provider_execution_attempt=has_provider_execution_attempt
        ):
            status = "unready:feed_capacity"
            event_code = "feed_capacity_reached"
            destination = event_logging.feed_capacity_reached
            facts = {
                "has_provider_execution_attempt": (
                    "true" if has_provider_execution_attempt else "false"
                )
            }
        case ExistingInProgress(start_receipt=receipt):
            status = "held:attempt_in_progress"
            event_code = "attempt_in_progress"
            destination = event_logging.attempt_in_progress
            facts = {
                "provider_attempt_key": receipt.provider_attempt_key,
                "execution_attempt_ref": receipt.execution_attempt_ref,
                "started_at": render_api_utc_timestamp(receipt.started_at),
            }
        case StartConflict(provider_attempt_key=attempt_key):
            status = "held:attempt_conflict"
            event_code = "attempt_conflict"
            destination = event_logging.attempt_conflict
            facts = {"provider_attempt_key": attempt_key}
        case _:
            status = "held:reconciliation"
            event_code = "reconciliation_required"
            destination = event_logging.reconciliation_required
            facts = _reconciliation_operator_facts(
                cast(ReconciliationEvidence, outcome)
            )
            facts.update(_implementation_event_facts(identity))
    # Emit evidence before the status write so its diagnostic survives a local
    # publication failure without introducing a second reporting schema.
    destination(_render_event(event_code, **facts))
    return status


async def _hold(
    status_board: AnalysisLaneStatusBoard,
    outcome: _HoldOutcome,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> int:
    stop_event = status_board.stop_event
    status = _report_hold(
        outcome,
        identity=identity,
        event_logging=event_logging,
    )
    status_board.set_hold(
        implementation_ref=identity.implementation_ref,
        status=status,
    )
    await stop_event.wait()
    return 1


def _retains_exact_replayable_terminal_reconciliation(
    terminal_intents: TerminalIntentRecoveryStore,
    evidence: ReconciliationEvidence | None,
    *,
    event_logging: ProviderEventLogging,
    job_ref: str,
) -> bool:
    """Prove forced HTTP close left this exact terminal command replayable."""

    try:
        intent = terminal_intents.load()
    except TerminalIntentError as error:
        # If the slot cannot be trusted, retain the controller's reconciliation
        # or fatal classification instead of claiming automatic replay is safe.
        event_logging.terminal_intent_store_failed(
            _render_event(
                "terminal_intent_store_failed",
                operation=error.operation,
                reason=error.reason,
            )
        )
        return False
    return _terminal_intent_matches_replayable_reconciliation(
        intent,
        evidence,
        job_ref=job_ref,
    )


def _terminal_intent_matches_replayable_reconciliation(
    intent: TerminalIntent | None,
    evidence: ReconciliationEvidence | None,
    *,
    job_ref: str,
) -> bool:
    """Bind replayable delivery uncertainty to one retained canonical command."""

    match evidence:
        case CompleteReconciliationNeeded():
            command_type = PreparedAttemptComplete
        case FailReconciliationNeeded():
            command_type = PreparedAttemptFail
        case _:
            return False
    return (
        intent is not None
        and evidence.reason
        in {
            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        }
        and evidence.protocol_failure_reason is None
        and intent.job_ref == job_ref
        and type(intent.command) is command_type
        and intent.provider_attempt_key == evidence.provider_attempt_key
        and intent.command.execution_attempt_ref == evidence.execution_attempt_ref
        and "sha256:" + sha256(intent.command.canonical_body).hexdigest()
        == evidence.terminal_command_sha256
    )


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


def _publish_status(path: Path, status_value: str) -> None:
    """Atomically publish one complete healthcheck-visible status value."""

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
    product: ProviderProduct,
    path: Path,
    *,
    maximum_shutdown_drain_seconds: float,
) -> ProviderExecutionPlan:
    """Read the configured file and delegate its document contract."""

    raw = _read_regular_file(path, maximum_bytes=_CONFIG_MAX_BYTES)
    plan = product.decode_config(raw)
    plan = require_product_execution_plan(product, plan)
    # Product decoders cannot grant more shutdown authority than deployment.
    require_shutdown_drain_limit(plan.shared, maximum_shutdown_drain_seconds)
    return plan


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


def _event(code: str, **facts: str) -> None:
    """Render bounded, injection-safe tokens into Docker's message-only log."""

    _LOGGER.info("%s", _render_event(code, **facts))


def _render_event(code: str, **facts: str) -> str:
    """Render bounded, injection-safe facts without choosing their destination."""

    if _OPERATOR_NAME.fullmatch(code) is None or any(
        _OPERATOR_NAME.fullmatch(name) is None
        or type(value) is not str
        or _OPERATOR_FACT_VALUE.fullmatch(value) is None
        for name, value in facts.items()
    ):
        raise ValueError("operator event facts must be bounded safe tokens")
    parts = [f"provider_event={code}"]
    parts.extend(f"{name}={value}" for name, value in facts.items())
    return " ".join(parts)


def _implementation_event_facts(identity: AnalysisImplementationIdentity) -> dict[str, str]:
    return {
        "implementation_ref": identity.implementation_ref,
        "analysis_kind_ref": identity.analysis_kind_ref,
    }


def _report_implementation_activation_failure(
    identity: AnalysisImplementationIdentity,
    *,
    reason: str,
    event_logging: ProviderEventLogging,
) -> None:
    event_logging.analysis_implementation_activation_failed(
        "provider_event=analysis_implementation_activation_failed "
        f"implementation_ref={identity.implementation_ref} "
        f"analysis_kind_ref={identity.analysis_kind_ref} reason={reason}"
    )


def _runner_event_facts(identity: AnalysisImplementationIdentity) -> dict[str, str]:
    return {
        **_implementation_event_facts(identity),
        "runner_ref": identity.runner_ref,
    }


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
            except _AnalysisImplementationPreparationStartupError as error:
                failure_facts = (
                    f"startup_stage={error.stage} "
                    f"implementation_ref={error.identity.implementation_ref} "
                    f"analysis_kind_ref={error.identity.analysis_kind_ref} "
                    f"preparation_stage={error.preparation_stage} "
                    f"reason={error.detail}"
                )
            except _InvalidAnalysisRuntimeOwnerStartupError as error:
                failure_facts = (
                    f"startup_stage={error.stage} "
                    f"implementation_ref={error.identity.implementation_ref} "
                    f"analysis_kind_ref={error.identity.analysis_kind_ref} "
                    f"reason={error.detail}"
                )
            except _StartupValidationError as error:
                failure_facts = (
                    f"startup_stage={error.stage} reason={error.detail!r}"
                )
            except Exception:
                failure_facts = ""
            # Command failure is observed only after the operation has ended.
            # Load once here so subtype-specific evidence and the command's
            # destination cannot see different policy snapshots.
            event_logging = ProviderEventLogging.load()
            if command == "run":
                message = "provider_event=process_failed"
                report_failure = event_logging.process_failed
            else:
                message = "provider_event=startup_validation_failed"
                report_failure = event_logging.startup_validation_failed
            if failure_facts:
                message += f" {failure_facts}"
            report_failure(message)
            return 2
        case _:
            return _usage(program_name)
