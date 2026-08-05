"""Own process control and lifecycle service ports for one analysis lane."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import cast, Protocol, TypeAlias

import magnet_provider.controller as _controller
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
import magnet_provider.terminal_delivery as _terminal_delivery
from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    RunAuthority,
)
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptComplete,
    PreparedAttemptFail,
)

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    AnalysisImplementationPreparationError,
    require_analysis_implementation_preparation_evidence,
)
from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
    require_analysis_runtime_owner,
    require_prepared_runtime_activation,
)
from magnet_provider.local_input import (
    LocalInputSnapshotError,
    read_bounded_regular_file,
)
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    require_provider_pace,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_status import (
    AnalysisLaneStatusBoard,
    ProviderHoldStatus,
    StatusPublishError,
    require_analysis_lane_status_board,
)
from magnet_provider.run_generation import RunGenerationIdentity
from magnet_provider.startup_documents import ProviderSigningCredential
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentRecoveryStore,
    TerminalIntentRuntimeStore,
    TerminalIntentUnavailable,
    require_terminal_intent_runtime_store,
    terminal_command_sha256,
)


_HoldOutcome: TypeAlias = (
    _job_feed.JobFeedPageBudgetReached
    | _run_outcome.ExistingInProgress
    | _run_outcome.StartConflict
    | _run_outcome.ReconciliationEvidence
)
_ANALYSIS_FAILURE_POLICY_MAX_BYTES = 16 * 1024


class AnalysisLaneProviderClient(
    _provider_protocol.ProviderProtocolClient,
    _job_feed.ProviderJobFeedClient,
    Protocol,
):
    """Complete Server A port required by one analysis lane."""


def require_analysis_lane_provider_client(
    value: object,
    /,
) -> AnalysisLaneProviderClient:
    _provider_protocol.require_provider_protocol_client(value)
    _job_feed.require_provider_job_feed_client(value)
    return cast(AnalysisLaneProviderClient, value)


class _TerminalRetryCutoff(RuntimeError):
    """Forced shutdown cut off delivery or retirement after durable retention."""


class AnalysisImplementationPreparationStartupError(RuntimeError):
    """Retain safe preparation evidence with the implementation that owns it."""

    def __init__(
        self,
        identity: AnalysisImplementationIdentity,
        *,
        preparation_stage: str,
        detail: str,
    ) -> None:
        self.stage = "analysis_implementation_preparation"
        self.identity = identity
        self.preparation_stage = (
            require_analysis_implementation_preparation_evidence(
                preparation_stage
            )
        )
        self.detail = require_analysis_implementation_preparation_evidence(
            detail
        )
        super().__init__(f"{self.stage}: {self.detail}")


class InvalidAnalysisRuntimeStartupError(RuntimeError):
    """Attribute one bounded live-runtime defect to its implementation."""

    def __init__(
        self,
        identity: AnalysisImplementationIdentity,
        *,
        detail: str,
    ) -> None:
        if detail not in {"invalid_runtime_owner", "invalid_running_lane"}:
            raise ValueError("invalid runtime detail must be a closed code")
        self.stage = "analysis_implementation"
        self.identity = identity
        self.detail = detail
        super().__init__(f"{self.stage}: {self.detail}")


@dataclass(slots=True)
class AnalysisLaneService:
    """Own one configured lane's activation and partially acquired resources."""

    configured: ConfiguredAnalysisLane
    terminal_intents: TerminalIntentRuntimeStore
    _runtime_owner: AnalysisRuntimeOwner | None = field(
        init=False,
        default=None,
        repr=False,
    )
    _activation_started: bool = field(init=False, default=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.configured) is not ConfiguredAnalysisLane:
            raise TypeError("configured analysis lane is invalid")
        self.terminal_intents = require_terminal_intent_runtime_store(
            self.terminal_intents
        )

    @property
    def identity(self) -> AnalysisImplementationIdentity:
        return self.configured.implementation.identity

    def activate(
        self,
        credential: ProviderSigningCredential,
    ) -> RunningAnalysisLane:
        if self._activation_started:
            raise RuntimeError("analysis lane activation has already been attempted")
        if type(credential) is not ProviderSigningCredential:
            raise TypeError("provider signing credential is invalid")
        self._activation_started = True
        prepared, authority = _prepare_lane_activation(self.configured, credential)
        event_logging = ProviderEventLogging.load()
        try:
            candidate = prepared.construct_owner()
        except Exception:
            _report_implementation_activation_failure(
                self.identity,
                reason="runtime_construction_failed",
                event_logging=event_logging,
            )
            raise
        try:
            owner = require_analysis_runtime_owner(candidate)
        except TypeError:
            raise InvalidAnalysisRuntimeStartupError(
                self.identity,
                detail="invalid_runtime_owner",
            ) from None
        self._runtime_owner = owner
        try:
            processor = prepared.activate_owner(owner)
        except Exception:
            _report_implementation_activation_failure(
                self.identity,
                reason="resource_preparation_failed",
                event_logging=event_logging,
            )
            raise
        try:
            return RunningAnalysisLane(
                configured=self.configured,
                authority=authority,
                runtime_owner=owner,
                processor=processor,
            )
        except (TypeError, ValueError):
            raise InvalidAnalysisRuntimeStartupError(
                self.identity,
                detail="invalid_running_lane",
            ) from None

    async def run(
        self,
        pace: ProviderPace,
        *,
        credential: ProviderSigningCredential,
        provider_client: AnalysisLaneProviderClient,
        status_board: AnalysisLaneStatusBoard,
        forced_shutdown: asyncio.Event,
    ) -> int:
        """Recover retained work before activating and serving this lane."""

        pace = require_provider_pace(pace)
        if type(credential) is not ProviderSigningCredential:
            raise TypeError("provider signing credential is invalid")
        if not isinstance(forced_shutdown, asyncio.Event):
            raise TypeError("forced shutdown event is invalid")
        provider_client = require_analysis_lane_provider_client(provider_client)
        status_board = require_analysis_lane_status_board(status_board)
        stop_event = status_board.stop_event
        recovery_exit = await _recover_terminal_intent(
            identity=self.identity,
            terminal_intents=self.terminal_intents,
            provider_client=provider_client,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            poll_interval=self.configured.policy.operational_poll_interval_seconds,
            pace=pace,
        )
        if recovery_exit is not None:
            return recovery_exit
        status_board.set_terminal_redelivery(
            self.identity.implementation_ref,
            False,
        )
        if stop_event.is_set():
            return 0
        return await _admit_serially(
            lane=self.activate(credential),
            provider_client=provider_client,
            terminal_intents=self.terminal_intents,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
        )

    async def interrupt(self) -> None:
        if self._runtime_owner is not None:
            await self._runtime_owner.interrupt()

    async def aclose(self) -> None:
        if self._runtime_owner is not None:
            await self._runtime_owner.aclose()

    def close_terminal_intents(self) -> None:
        self.terminal_intents.close()


def validate_analysis_lane_startup(
    configured: ConfiguredAnalysisLane,
    credential: ProviderSigningCredential,
) -> None:
    """Validate lane-owned startup inputs without constructing a runtime owner."""

    if type(credential) is not ProviderSigningCredential:
        raise TypeError("provider signing credential is invalid")
    _prepare_lane_activation(configured, credential)


def _prepare_lane_activation(
    configured: ConfiguredAnalysisLane,
    credential: ProviderSigningCredential,
) -> tuple[PreparedRuntimeActivation, RunAuthority]:
    implementation = configured.implementation
    failure_policy = _load_failure_policy(implementation)
    prepared = _prepare_analysis_implementation(configured)
    authority = _construct_run_authority(
        implementation,
        configured.policy,
        credential,
        failure_policy,
    )
    return prepared, authority


def _load_failure_policy(
    implementation: AnalysisImplementation,
) -> AnalysisFailurePolicy:
    try:
        raw = read_bounded_regular_file(
            implementation.failure_policy_path,
            maximum_bytes=_ANALYSIS_FAILURE_POLICY_MAX_BYTES,
        )
    except LocalInputSnapshotError:
        raise AnalysisImplementationPreparationStartupError(
            implementation.identity,
            preparation_stage="failure_policy",
            detail="input_unavailable",
        ) from None
    try:
        policy = implementation.parse_failure_policy(raw)
    except AnalysisImplementationPreparationError as error:
        raise AnalysisImplementationPreparationStartupError(
            implementation.identity,
            preparation_stage=error.stage,
            detail=error.reason,
        ) from None
    if type(policy) is not AnalysisFailurePolicy:
        raise AnalysisImplementationPreparationStartupError(
            implementation.identity,
            preparation_stage="failure_policy",
            detail="invalid_parser_result",
        ) from None
    return policy


def _prepare_analysis_implementation(
    configured: ConfiguredAnalysisLane,
) -> PreparedRuntimeActivation:
    try:
        candidate = configured.implementation.prepare()
    except AnalysisImplementationPreparationError as error:
        raise AnalysisImplementationPreparationStartupError(
            configured.implementation.identity,
            preparation_stage=error.stage,
            detail=error.reason,
        ) from None
    try:
        return require_prepared_runtime_activation(candidate)
    except TypeError:
        raise AnalysisImplementationPreparationStartupError(
            configured.implementation.identity,
            preparation_stage="runtime_activation",
            detail="invalid_preparer_result",
        ) from None


def _construct_run_authority(
    implementation: AnalysisImplementation,
    policy: AnalysisLanePolicy,
    credential: ProviderSigningCredential,
    failure_policy: AnalysisFailurePolicy,
) -> RunAuthority:
    generation = RunGenerationIdentity(
        provider_ref=credential.provider_ref,
        analysis_kind_ref=implementation.identity.analysis_kind_ref,
        generation_id=policy.generation_id,
        scope=policy.generation_scope,
    )
    return RunAuthority(
        generation=generation,
        result_schema_id=implementation.result_schema_id,
        maximum_result_bytes=implementation.maximum_result_bytes,
        failure_policy=failure_policy,
    )


def _report_implementation_activation_failure(
    identity: AnalysisImplementationIdentity,
    *,
    reason: str,
    event_logging: ProviderEventLogging,
) -> None:
    event_logging.emit(
        _events.AnalysisImplementationActivationFailed(
            implementation_ref=identity.implementation_ref,
            analysis_kind_ref=identity.analysis_kind_ref,
            reason=reason,
        )
    )


async def _admit_serially(
    *,
    lane: RunningAnalysisLane,
    provider_client: AnalysisLaneProviderClient,
    terminal_intents: TerminalIntentRecoveryStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
) -> int:
    """Consume complete feed traversals while admitting at most one Job."""

    policy = lane.configured.policy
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
                    lane,
                    event_logging=traversal_event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
            traversal = _job_feed.traverse_job_feed(
                lane.authority.generation,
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
                    and type(feed_outcome)
                    in {_job_feed.JobFeedExhausted, _job_feed.SelectedJob}
                ):
                    # A fresh feed result is the process root's single readiness
                    # recovery fact. Controller calls may recover sooner, but
                    # they do not acquire a second health-publication seam.
                    status_board.set_feed_available(
                        lane.identity.implementation_ref, True
                    )
                    awaiting_feed_recovery = False
                is_first_feed_outcome = False
                match feed_outcome:
                    case _job_feed.JobFeedExhausted():
                        if awaiting_feed_recovery:
                            # The selected-Job path already paced this outage.
                            # Start a fresh traversal now so only a new provider API
                            # response can restore readiness.
                            break
                        if has_provider_execution_attempt:
                            has_provider_execution_attempt = False
                            break
                        if await call_provider_pace(pace, stop_event, poll_interval):
                            return 0
                        break
                    case _job_feed.JobFeedPageBudgetReached():
                        return await _hold(
                            status_board,
                            feed_outcome,
                            identity=lane.identity,
                            event_logging=traversal_event_logging,
                        )
                    case _job_feed.JobFeedUnavailable():
                        if not awaiting_feed_recovery:
                            status_board.set_feed_available(
                                lane.identity.implementation_ref, False
                            )
                        awaiting_feed_recovery = True
                        traversal_event_logging.emit(_events.JobFeedUnavailable())
                        if await call_provider_pace(pace, stop_event, poll_interval):
                            return 0
                        break
                    case _provider_protocol.ProviderProtocolFailure(reason=reason):
                        raise _run_outcome.FatalRunError(
                            f"provider_feed_protocol_failure:{reason.value}"
                        )
                    case _job_feed.SelectedJob():
                        action = await _run_selected_job(
                            feed_outcome,
                            lane=lane,
                            provider_client=provider_client,
                            terminal_intents=terminal_intents,
                            status_board=status_board,
                            forced_shutdown=forced_shutdown,
                            pace=pace,
                        )
                        if type(action) in {
                            _run_outcome.InputReadUnavailable,
                            _run_outcome.StartNotDelivered,
                        }:
                            awaiting_feed_recovery = True
                        elif action is not None:
                            return action
                    case _:
                        raise _run_outcome.FatalRunError("unexpected_job_feed_outcome")
            else:
                raise _run_outcome.FatalRunError("job_feed_missing_terminal_fact")
        except StatusPublishError:
            # A second write would not repair the failed transition and could
            # overwrite the last truthful record with a state never reached.
            traversal_event_logging.emit(_events.StatusPublishFailed())
            return 1
        except _run_outcome.FatalRunError as error:
            traversal_event_logging.emit(
                _events.FatalRun(error_reason=error.reason)
            )
        except _job_feed.JobFeedError as error:
            traversal_event_logging.emit(
                _events.JobFeedInvalid(reason=error.reason)
            )
        except Exception:
            # Exception text and tracebacks may retain inputs or remote content.
            # Publish only the stable operator event and closed lifecycle state.
            traversal_event_logging.emit(_events.UnexpectedInternalException())
        else:
            continue
        try:
            status_board.publish_fatal()
        except StatusPublishError:
            traversal_event_logging.emit(_events.StatusPublishFailed())
        return 1
    return 0


async def _recover_terminal_intent(
    *,
    identity: AnalysisImplementationIdentity,
    terminal_intents: TerminalIntentRecoveryStore,
    provider_client: _terminal_delivery.TerminalDeliveryProviderClient,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    poll_interval: float,
    pace: ProviderPace,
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
            event_logging.emit(
                _events.TerminalIntentStoreUnavailable(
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
            if await call_provider_pace(pace, stop_event, poll_interval):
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
            if await call_provider_pace(pace, stop_event, poll_interval):
                return 0
        except TerminalIntentError as error:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"terminal_intent_{error.operation}_{error.reason}",
            )
    if reported_store_failure_phases:
        event_logging.emit(_events.TerminalIntentStoreRecovered())
    if intent is None:
        return None
    if stop_event.is_set():
        # Loading is pre-effect. A stop observed at this boundary leaves the
        # durable command untouched rather than beginning a new HTTP mutation.
        return 0
    event_logging.emit(
        _events.TerminalIntentRecovered(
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
        if await call_provider_pace(pace, None, poll_interval):
            raise _TerminalRetryCutoff
        return True

    async def wait_before_retirement_retry(
        store_unavailability: TerminalIntentUnavailable,
    ) -> bool:
        report_store_unavailable("retirement", store_unavailability)
        return await wait_after_durable_terminal_retry()

    try:
        outcome = await _terminal_delivery.deliver_retained_terminal_intent(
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
    except _run_outcome.FatalRunError as error:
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
        _run_outcome.CompleteReconciliationNeeded,
        _run_outcome.FailReconciliationNeeded,
    ):
        return await _hold(
            status_board,
            outcome,
            identity=identity,
            event_logging=event_logging,
        )
    if type(outcome) not in (
        AttemptCompleteReceipt,
        AttemptFailReceipt,
        _run_outcome.JobCancelled,
    ):
        raise _run_outcome.FatalRunError("terminal_intent_recovery_outcome")
    event_logging.emit(
        _events.TerminalIntentRetired(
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

    event_logging.emit(_events.FatalRun(reason=reason))
    try:
        status_board.publish_fatal()
    except StatusPublishError:
        event_logging.emit(_events.StatusPublishFailed())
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
    pace: ProviderPace
    terminal_retry_error: Exception | None = field(init=False, default=None)
    operation_control_error: Exception | None = field(init=False, default=None)
    _announced_terminal_retry_events: set[type[_events.ProviderEvent]] = field(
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
            if type(available) is not bool:
                raise TypeError("attempt observation availability is invalid")
            if not available and not self._attempt_observation_unready:
                self._attempt_observation_unready = True
                self.event_logging.emit(
                    _events.AttemptObservationUnavailable()
                )
            elif available and self._attempt_observation_unready:
                self._attempt_observation_unready = False
                self.event_logging.emit(
                    _events.AttemptObservationRecovered()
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
        if type(available) is not bool:
            error = TypeError("analysis availability is invalid")
            self._retain_operation_control_error(error)
            return False
        try:
            if not available and not self._analysis_unready:
                self._analysis_unready = True
                self.event_logging.emit(
                    _events.AnalysisUnavailable(
                        implementation_ref=self.identity.implementation_ref,
                        analysis_kind_ref=self.identity.analysis_kind_ref,
                    )
                )
            elif available and self._analysis_unready:
                self._analysis_unready = False
                self.event_logging.emit(
                    _events.AnalysisRecovered(
                        retry_count=self._analysis_retry_count,
                        implementation_ref=self.identity.implementation_ref,
                        analysis_kind_ref=self.identity.analysis_kind_ref,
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
            return not await call_provider_pace(self.pace, None, interval)
        except Exception as error:
            self._retain_operation_control_error(error)
            return False

    async def wait_before_attempt_observation(self) -> bool:
        try:
            # None makes this a delay, not a stop-aware admission wait. An
            # already-started Attempt remains owned throughout graceful drain.
            return not await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
            )
        except Exception as error:
            # Pacing is process-owned control. Do not let an adapter failure
            # cross the controller boundary disguised as processor failure.
            self._retain_operation_control_error(error)
            return False

    def _announce_terminal_retry(
        self,
        event: _events.ProviderEvent,
    ) -> None:
        event_type = type(event)
        if event_type in self._announced_terminal_retry_events:
            return
        first_retry_event = not self._announced_terminal_retry_events
        self.event_logging.emit(event)
        self._announced_terminal_retry_events.add(event_type)
        if first_retry_event:
            self.status_board.set_terminal_redelivery(
                self.identity.implementation_ref, True
            )

    async def wait_before_terminal_retention_retry(
        self, store_unavailability: TerminalIntentUnavailable
    ) -> bool:
        try:
            if type(store_unavailability) is not TerminalIntentUnavailable:
                raise TypeError("terminal retry unavailability is invalid")
            self._announce_terminal_retry(
                _events.TerminalRetentionUnavailable(
                    operation=store_unavailability.operation,
                    reason=store_unavailability.reason,
                )
            )
            # Before retention, no durable command exists for a successor.
            # Declining the retry lets the controller preserve that exact fact
            # in reconciliation rather than pretend replay is possible.
            return not await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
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
            if type(store_unavailability) is not TerminalIntentUnavailable:
                raise TypeError("terminal retry unavailability is invalid")
            self._announce_terminal_retry(
                _events.TerminalRetirementUnavailable(
                    operation=store_unavailability.operation,
                    reason=store_unavailability.reason,
                )
            )
            # The exact command is already durable. A forced cutoff can leave
            # it for startup recovery without weakening delivery evidence.
            if await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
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
                _events.TerminalDeliveryUnavailable()
            )
            if await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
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
    selection: _job_feed.SelectedJob,
    *,
    lane: RunningAnalysisLane,
    provider_client: _provider_protocol.ProviderProtocolClient,
    terminal_intents: TerminalIntentRecoveryStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
) -> int | None | _run_outcome.InputReadUnavailable | _run_outcome.StartNotDelivered:
    """Own process status and pacing around one controller lifecycle.

    ``run_one`` retains mutation ordering and reconciliation authority. These
    callbacks expose dependency availability and retry delays to the process
    root without letting operational control failures masquerade as analysis
    outcomes. ``None`` resumes admission. ``InputReadUnavailable`` or
    ``StartNotDelivered`` returns to feed traversal after publishing API
    unavailability; an integer ends the process operation.
    """

    policy = lane.configured.policy
    identity = lane.identity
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
            outcome = await _controller.run_one(
                selection,
                event_logging=event_logging,
                implementation_ref=identity.implementation_ref,
                authority=lane.authority,
                provider_client=provider_client,
                analysis_processor=lane.processor,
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
        except _run_outcome.FatalRunError as error:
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
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
            }:
                raise _run_outcome.FatalRunError("terminal_retry_outcome")
            _report_hold(
                outcome,
                identity=identity,
                event_logging=event_logging,
            )
            raise control.terminal_retry_error
        if control.operation_control_error is not None:
            if type(outcome) in {
                _run_outcome.AnalysisReconciliationNeeded,
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
            }:
                _report_hold(
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            raise control.operation_control_error
        match outcome:
            case (
                AttemptCompleteReceipt()
                | AttemptFailReceipt()
                | _run_outcome.JobCancelled()
            ):
                if type(outcome) is _run_outcome.JobCancelled:
                    event_logging.emit(
                        _events.JobCancelled(
                            provider_attempt_key=outcome.provider_attempt_key,
                            execution_attempt_ref=outcome.execution_attempt_ref,
                        )
                    )
                # A terminal operation may retire processor availability. Withdraw
                # ready before revalidation; restore the independently known
                # Server A status only after the processor is available.
                status_board.revalidate_processor_after_terminal(
                    identity.implementation_ref
                )
                if not await _wait_for_processor_ready(
                    lane,
                    event_logging=event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
                return None
            case _run_outcome.StaleSelection():
                return None
            case _run_outcome.ExistingTerminal(start_receipt=receipt):
                event_logging.emit(
                    _events.AttemptTerminalReplayed(
                        job_ref=selection.input_facts.job_ref,
                        provider_attempt_key=receipt.provider_attempt_key,
                        execution_attempt_ref=receipt.execution_attempt_ref,
                        disposition=receipt.disposition,
                        started_at=receipt.started_at,
                    )
                )
                return None
            case _run_outcome.SelectionNotAdmitted():
                return None
            case _run_outcome.AnalysisProcessorUnavailable():
                if not await _wait_for_processor_ready(
                    lane,
                    event_logging=event_logging,
                    starts_unavailable=True,
                    status_board=status_board,
                    poll_interval=poll_interval,
                    pace=pace,
                ):
                    return 0
            case _run_outcome.InputReadUnavailable() | _run_outcome.StartNotDelivered():
                status_board.set_feed_available(
                    identity.implementation_ref,
                    False,
                )
                event_logging.emit(_events.ServerAUnavailable())
                if await call_provider_pace(pace, stop_event, poll_interval):
                    return 0
                return outcome
            case _run_outcome.ExistingInProgress() | _run_outcome.StartConflict():
                return await _hold(
                    status_board,
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            case (
                _run_outcome.StartReconciliationNeeded()
                | _run_outcome.CompleteReconciliationNeeded()
                | _run_outcome.FailReconciliationNeeded()
                | _run_outcome.AnalysisReconciliationNeeded()
            ):
                return await _hold(
                    status_board,
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
            case _:
                raise _run_outcome.FatalRunError("unexpected_run_outcome")
    return 0


async def _wait_for_processor_ready(
    lane: RunningAnalysisLane,
    *,
    event_logging: ProviderEventLogging,
    starts_unavailable: bool,
    status_board: AnalysisLaneStatusBoard,
    poll_interval: float,
    pace: ProviderPace,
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
        status_board.set_processor_ready(
            lane.identity.implementation_ref, False
        )
        if unavailability_reported:
            return
        implementation = lane
        event_logging.emit(
            _events.AnalysisProcessorUnavailable(
                implementation_ref=(
                    implementation.identity.implementation_ref
                ),
                analysis_kind_ref=implementation.identity.analysis_kind_ref,
            )
        )
        unavailability_reported = True

    if starts_unavailable:
        publish_unavailable()
        if await call_provider_pace(pace, stop_event, poll_interval):
            return False
    while not stop_event.is_set():
        try:
            processor_ready = await lane.processor.ensure_ready()
        except Exception:
            raise _run_outcome.FatalRunError(
                "analysis_processor_readiness_exception"
            ) from None
        if type(processor_ready) is not bool:
            raise _run_outcome.FatalRunError("analysis_processor_readiness_result")
        if stop_event.is_set():
            return False
        if processor_ready:
            status_board.set_processor_ready(
                lane.identity.implementation_ref, True
            )
            return True
        publish_unavailable()
        if await call_provider_pace(pace, stop_event, poll_interval):
            return False
    return False


def _reconciliation_required_event(
    outcome: _run_outcome.ReconciliationEvidence,
    identity: AnalysisImplementationIdentity,
) -> _events.ReconciliationRequired:
    """Project only the bounded facts owned by the operator event surface.

    Validated response objects and private ``FatalRunError`` details are
    deliberately excluded. An added evidence type must choose its projection
    here before the process can report it.
    """

    match outcome:
        case _run_outcome.StartReconciliationNeeded() if (
            type(outcome) is _run_outcome.StartReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="required",
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.AnalysisReconciliationNeeded() if (
            type(outcome) is _run_outcome.AnalysisReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="analysis",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                reconciliation_reason=outcome.reason.value,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.CompleteReconciliationNeeded() if (
            type(outcome) is _run_outcome.CompleteReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason.value,
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.FailReconciliationNeeded() if (
            type(outcome) is _run_outcome.FailReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason.value,
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidStartResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidStartResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="invalid_response",
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingStartResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingStartResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="drifting_response",
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidCompleteResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidCompleteResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="invalid_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingCompleteResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingCompleteResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="drifting_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidFailResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidFailResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="invalid_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingFailResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingFailResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="drifting_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _:
            raise _run_outcome.FatalRunError("unexpected_reconciliation_evidence")


def _report_hold(
    outcome: _HoldOutcome,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> ProviderHoldStatus:
    """Report one closed hold fact and return its health-facing status."""

    match outcome:
        case _job_feed.JobFeedPageBudgetReached(
            has_provider_execution_attempt=has_provider_execution_attempt
        ):
            event_logging.emit(
                _events.FeedCapacityReached(
                    has_provider_execution_attempt=(
                        has_provider_execution_attempt
                    )
                )
            )
            return ProviderHoldStatus.FEED_CAPACITY
        case _run_outcome.ExistingInProgress(start_receipt=receipt):
            event_logging.emit(
                _events.AttemptInProgress(
                    provider_attempt_key=receipt.provider_attempt_key,
                    execution_attempt_ref=receipt.execution_attempt_ref,
                    started_at=receipt.started_at,
                )
            )
            return ProviderHoldStatus.ATTEMPT_IN_PROGRESS
        case _run_outcome.StartConflict(provider_attempt_key=provider_attempt_key):
            event_logging.emit(
                _events.AttemptConflict(
                    provider_attempt_key=provider_attempt_key
                )
            )
            return ProviderHoldStatus.ATTEMPT_CONFLICT
        case _:
            event_logging.emit(
                _reconciliation_required_event(
                    cast(_run_outcome.ReconciliationEvidence, outcome),
                    identity,
                )
            )
            return ProviderHoldStatus.RECONCILIATION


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
    evidence: _run_outcome.ReconciliationEvidence | None,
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
        event_logging.emit(
            _events.TerminalIntentStoreFailed(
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
    evidence: _run_outcome.ReconciliationEvidence | None,
    *,
    job_ref: str,
) -> bool:
    """Bind replayable delivery uncertainty to one retained canonical command."""

    match evidence:
        case _run_outcome.CompleteReconciliationNeeded():
            command_type = PreparedAttemptComplete
        case _run_outcome.FailReconciliationNeeded():
            command_type = PreparedAttemptFail
        case _:
            return False
    return (
        intent is not None
        and evidence.reason
        in {
            _run_outcome.TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        }
        and evidence.protocol_failure_reason is None
        and intent.job_ref == job_ref
        and type(intent.command) is command_type
        and intent.provider_attempt_key == evidence.provider_attempt_key
        and intent.command.execution_attempt_ref == evidence.execution_attempt_ref
        and terminal_command_sha256(intent.command)
        == evidence.terminal_command_sha256
    )
