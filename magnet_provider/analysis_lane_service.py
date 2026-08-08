"""Own startup, feed traversal, and process control for one analysis lane.

Selected-Job lifecycle decisions belong to ``magnet_provider.controller``.
This module deliberately sees only the small disposition returned by that
owner; it does not interpret Attempt, reconciliation, or terminal outcomes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import cast, Protocol

import magnet_provider.analysis_lane_hold as _lane_hold
import magnet_provider.analysis_lane_recovery as _lane_recovery
import magnet_provider.analysis_processor_readiness as _processor_readiness
import magnet_provider.controller as _controller
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
from magnet_provider.analysis_contract import AnalysisFailurePolicy, RunAuthority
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
from magnet_provider.local_input import LocalInputSnapshotError, read_bounded_regular_file
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    require_provider_pace,
)
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import (
    AnalysisLaneStatusBoard,
    StatusPublishError,
    require_analysis_lane_status_board,
)
from magnet_provider.run_generation import RunGenerationIdentity
from magnet_provider.startup_documents import ProviderSigningCredential
from magnet_provider.terminal_intent import (
    TerminalIntentLoadStore,
    TerminalIntentRuntimeStore,
    require_terminal_intent_runtime_store,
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
        self.preparation_stage = require_analysis_implementation_preparation_evidence(
            preparation_stage
        )
        self.detail = require_analysis_implementation_preparation_evidence(detail)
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
        """Activate and serve this lane after process-owned startup recovery."""

        pace = require_provider_pace(pace)
        if type(credential) is not ProviderSigningCredential:
            raise TypeError("provider signing credential is invalid")
        if not isinstance(forced_shutdown, asyncio.Event):
            raise TypeError("forced shutdown event is invalid")
        provider_client = require_analysis_lane_provider_client(provider_client)
        status_board = require_analysis_lane_status_board(status_board)
        stop_event = status_board.stop_event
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

    async def recover_terminal_intent(
        self,
        pace: ProviderPace,
        *,
        provider_client: AnalysisLaneProviderClient,
        status_board: AnalysisLaneStatusBoard,
        forced_shutdown: asyncio.Event,
    ) -> int | None:
        """Recover this lane's one durable terminal obligation."""

        pace = require_provider_pace(pace)
        if not isinstance(forced_shutdown, asyncio.Event):
            raise TypeError("forced shutdown event is invalid")
        provider_client = require_analysis_lane_provider_client(provider_client)
        status_board = require_analysis_lane_status_board(status_board)
        return await _lane_recovery.recover_retained_terminal_intent(
            identity=self.identity,
            policy=self.configured.policy,
            terminal_intents=self.terminal_intents,
            provider_client=provider_client,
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
    terminal_intents: TerminalIntentRuntimeStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
) -> int:
    """Traverse the feed while delegating each selection as one closed unit."""

    policy = lane.configured.policy
    stop_event = status_board.stop_event
    poll_interval = policy.operational_poll_interval_seconds
    awaiting_feed_recovery = True

    # Prior-attempt Jobs get one complete traversal before the lane switches to
    # the never-attempted view.  This is feed policy only; selected-Job lifecycle
    # state never leaks back into this loop.
    has_provider_execution_attempt = True
    first_traversal = True

    while not stop_event.is_set():
        traversal_event_logging = ProviderEventLogging.load()
        try:
            if first_traversal:
                first_traversal = False
                if not await _processor_readiness.wait_for_processor_ready(
                    lane,
                    event_logging=traversal_event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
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
                    # Only a newly observed traversal response restores the feed
                    # availability fact after a feed/read/start outage.
                    status_board.set_feed_available(
                        lane.identity.implementation_ref, True
                    )
                    awaiting_feed_recovery = False
                is_first_feed_outcome = False

                match feed_outcome:
                    case _job_feed.JobFeedExhausted():
                        if awaiting_feed_recovery:
                            # A selected-Job outage may occur after a page was
                            # already read.  Those candidates remain valid to
                            # consume, but exhaustion starts a fresh traversal so
                            # only new Server A evidence can restore readiness.
                            break
                        if has_provider_execution_attempt:
                            has_provider_execution_attempt = False
                            break
                        if await call_provider_pace(pace, stop_event, poll_interval):
                            return 0
                        break

                    case _job_feed.JobFeedPageBudgetReached():
                        return await _lane_hold.hold_analysis_lane(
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
                        disposition = await _run_selected_job(
                            feed_outcome,
                            lane=lane,
                            provider_client=provider_client,
                            terminal_intents=terminal_intents,
                            status_board=status_board,
                            forced_shutdown=forced_shutdown,
                            pace=pace,
                            as_disposition=True,
                        )

                        # The production implementation returns only
                        # SelectedJobDisposition.  The integer branch preserves
                        # the historical private integration seam until those
                        # focused tests move to the disposition contract.
                        if type(disposition) is int:
                            if disposition not in {0, 1}:
                                raise _run_outcome.FatalRunError(
                                    "selected_job_disposition"
                                )
                            return disposition

                        match disposition:
                            case _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL:
                                pass
                            case _controller.SelectedJobDisposition.START_FRESH_TRAVERSAL:
                                # The selected-Job owner has already withdrawn
                                # Server A readiness and paced once.  Keep
                                # candidates already obtained from this traversal;
                                # only the next traversal may restore readiness.
                                awaiting_feed_recovery = True
                            case _controller.SelectedJobDisposition.EXIT_SUCCESS:
                                return 0
                            case _controller.SelectedJobDisposition.EXIT_FAILURE:
                                return 1
                            case _:
                                raise _run_outcome.FatalRunError(
                                    "selected_job_disposition"
                                )

                    case _:
                        raise _run_outcome.FatalRunError(
                            "unexpected_job_feed_outcome"
                        )
            else:
                raise _run_outcome.FatalRunError("job_feed_missing_terminal_fact")

        except StatusPublishError:
            # A second write would not repair the failed transition and could
            # replace the last truthful status with a state never reached.
            traversal_event_logging.emit(_events.StatusPublishFailed())
            return 1
        except _run_outcome.FatalRunError as error:
            traversal_event_logging.emit(_events.FatalRun(error_reason=error.reason))
        except _job_feed.JobFeedError as error:
            traversal_event_logging.emit(_events.JobFeedInvalid(reason=error.reason))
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


# These forwarding seams keep existing focused integration tests on the same
# implementation while production admission consumes only dispositions.  They
# contain no selected-Job policy and can disappear when those tests migrate.
async def _run_selected_job(
    selection: _job_feed.SelectedJob,
    *,
    lane: RunningAnalysisLane,
    provider_client: _provider_protocol.ProviderProtocolClient,
    terminal_intents: TerminalIntentRuntimeStore,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
    as_disposition: bool = False,
) -> (
    _controller.SelectedJobDisposition
    | int
    | None
    | _run_outcome.InputReadUnavailable
    | _run_outcome.StartNotDelivered
):
    if as_disposition:
        return await _controller.run_selected_job(
            selection,
            lane=lane,
            provider_client=provider_client,
            terminal_intents=terminal_intents,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
        )
    return await _controller._run_selected_job(
        selection,
        lane=lane,
        provider_client=provider_client,
        terminal_intents=terminal_intents,
        status_board=status_board,
        forced_shutdown=forced_shutdown,
        pace=pace,
    )


def _retains_exact_replayable_terminal_reconciliation(
    terminal_intents: TerminalIntentLoadStore,
    evidence: _run_outcome.ReconciliationEvidence | None,
    *,
    event_logging: ProviderEventLogging,
    job_ref: str,
) -> bool:
    """Compatibility forwarder to the selected-Job replay-inspection owner."""

    return _controller._retains_exact_replayable_terminal_reconciliation(
        terminal_intents,
        evidence,
        event_logging=event_logging,
        job_ref=job_ref,
    )
