"""Own startup, feed traversal, and process control for one analysis lane.

Selected-Job lifecycle decisions belong to ``magnet_provider.controller``.
This module deliberately sees only the small disposition returned by that
owner; it does not interpret Attempt, reconciliation, or terminal outcomes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob

import magnet_provider.analysis_lane_hold as _lane_hold
import magnet_provider.analysis_processor_readiness as _processor_readiness
import magnet_provider.controller as _controller
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
from provider_core.controller import AttemptController
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.ownership import AttemptClaims
from collections.abc import Callable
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
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.runner_session import ScientificRetryRequiresCpu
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
from provider_core.validation.upstream.nmr.v1.credential import ProviderCredential


_ANALYSIS_FAILURE_POLICY_MAX_BYTES = 16 * 1024
_FEED_RETRY_MAX_SECONDS = 60.0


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


@dataclass(slots=True, eq=False)
class AnalysisLaneService:
    """Own one configured lane's activation and partially acquired resources."""

    configured: ConfiguredAnalysisLane
    _runtime_owner: AnalysisRuntimeOwner | None = field(
        init=False,
        default=None,
        repr=False,
    )
    _activation_started: bool = field(init=False, default=False, repr=False)
    _prepared_activation: tuple[PreparedRuntimeActivation, RunAuthority] | None = field(
        init=False, default=None, repr=False,
    )
    current_controller: AttemptController | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if type(self.configured) is not ConfiguredAnalysisLane:
            raise TypeError("configured analysis lane is invalid")

    @property
    def identity(self) -> AnalysisImplementationIdentity:
        return self.configured.implementation.identity

    def prepare(self, credential: ProviderCredential) -> None:
        """Capture admission before provider effects and retain it for activation."""
        if self._activation_started or self._prepared_activation is not None:
            raise RuntimeError("analysis lane preparation has already completed")
        self._prepared_activation = _prepare_lane_activation(self.configured, credential)

    def activate(
        self,
        credential: ProviderCredential,
    ) -> RunningAnalysisLane:
        if self._activation_started:
            raise RuntimeError("analysis lane activation has already been attempted")
        self._activation_started = True
        if self._prepared_activation is None:
            self._prepared_activation = _prepare_lane_activation(self.configured, credential)
        prepared, authority = self._prepared_activation
        self._prepared_activation = None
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
        credential: ProviderCredential,
        new_attempt_api: Callable[[], ProviderAPI],
        new_delivery_client: Callable[[], SharedDeliveryClient],
        intake_api: ProviderAPI,
        status_board: AnalysisLaneStatusBoard,
        forced_shutdown: asyncio.Event,
        claims: AttemptClaims,
    ) -> int:
        """Activate and serve this lane using the shared terminal handoff."""

        pace = require_provider_pace(pace)
        if not isinstance(forced_shutdown, asyncio.Event):
            raise TypeError("forced shutdown event is invalid")
        status_board = require_analysis_lane_status_board(status_board)
        stop_event = status_board.stop_event
        if stop_event.is_set():
            return 0
        return await _admit_serially(
            lane=self.activate(credential),
            new_attempt_api=new_attempt_api,
            new_delivery_client=new_delivery_client,
            intake_api=intake_api,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
            claims=claims,
            retain_controller=self._retain_controller,
        )

    def _retain_controller(self, controller: AttemptController) -> None:
        self.current_controller = controller

    async def interrupt(self) -> None:
        if self._runtime_owner is not None:
            await self._runtime_owner.interrupt()

    async def aclose(self) -> None:
        if self._runtime_owner is not None:
            await self._runtime_owner.aclose()


def validate_analysis_lane_startup(
    configured: ConfiguredAnalysisLane,
    credential: ProviderCredential,
) -> None:
    """Validate lane-owned startup inputs without constructing a runtime owner."""

    _prepare_lane_activation(configured, credential)


def _prepare_lane_activation(
    configured: ConfiguredAnalysisLane,
    credential: ProviderCredential,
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
    except LocalInputSnapshotError as error:
        raise AnalysisImplementationPreparationStartupError(
            implementation.identity,
            preparation_stage="failure_policy",
            detail=error.reason.value,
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
    credential: ProviderCredential,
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
    new_attempt_api: Callable[[], ProviderAPI],
    new_delivery_client: Callable[[], SharedDeliveryClient],
    intake_api: ProviderAPI,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
    claims: AttemptClaims,
    retain_controller: Callable[[AttemptController], None],
) -> int:
    """Traverse the feed while delegating each selection as one closed unit."""

    policy = lane.configured.policy
    stop_event = status_board.stop_event
    poll_interval = policy.operational_poll_interval_seconds
    awaiting_feed_recovery = True
    next_feed_retry_interval: float | None = None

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
                has_provider_execution_attempt=False,
                page_limit=policy.feed_page_size,
                maximum_pages=policy.feed_maximum_pages,
                intake_api=intake_api,
            )
            is_first_feed_outcome = True

            while True:
                try:
                    feed_outcome = await anext(traversal)
                except StopAsyncIteration:
                    raise _run_outcome.FatalRunError("job_feed_missing_terminal_fact") from None
                except ApiFailure as failure:
                    await intake_api.retire(owner=intake_api)
                    traversal_event_logging.emit(_events.ProviderIntakeReadFailed(
                        operation="jobs", implementation_ref=lane.identity.implementation_ref,
                        detail=core_failure_diagnostic(failure),
                    ))
                    if not intake_api.can_retry_job_discovery(failure):
                        raise _run_outcome.FatalRunError("provider_feed_read_failed") from None
                    retry_interval = poll_interval if next_feed_retry_interval is None else next_feed_retry_interval
                    next_feed_retry_interval = min(retry_interval * 2, max(poll_interval, _FEED_RETRY_MAX_SECONDS))
                    minimum_delay = failure.retry_after_seconds or None
                    traversal_event_logging.emit(_events.JobFeedUnavailable(
                        implementation_ref=lane.identity.implementation_ref,
                        reason="api_read_failure", retry_interval_seconds=str(retry_interval),
                        minimum_delay_seconds=None if minimum_delay is None else str(minimum_delay),
                    ))
                    if not awaiting_feed_recovery:
                        status_board.set_feed_available(lane.identity.implementation_ref, False)
                    awaiting_feed_recovery = True
                    if await call_provider_pace(pace, stop_event, retry_interval, minimum_delay_seconds=minimum_delay):
                        return 0
                    break
                if stop_event.is_set():
                    return 0
                if (
                    is_first_feed_outcome
                    and awaiting_feed_recovery
                    and type(feed_outcome)
                    in {_job_feed.JobFeedExhausted, DiscoveredJob}
                ):
                    # Only a newly observed traversal response restores the feed
                    # availability fact after a feed/read/start outage.
                    status_board.set_feed_available(
                        lane.identity.implementation_ref, True
                    )
                    awaiting_feed_recovery = False
                    if next_feed_retry_interval is not None:
                        traversal_event_logging.emit(_events.JobFeedRecovered(
                            implementation_ref=lane.identity.implementation_ref,
                        ))
                        next_feed_retry_interval = None
                is_first_feed_outcome = False

                match feed_outcome:
                    case _job_feed.JobFeedExhausted():
                        if awaiting_feed_recovery:
                            # A selected-Job outage may occur after a page was
                            # already read.  Those candidates remain valid to
                            # consume, but exhaustion starts a fresh traversal so
                            # only new Server A evidence can restore readiness.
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

                    case DiscoveredJob():
                        disposition = await _controller.run_selected_job(
                            feed_outcome,
                            lane=lane,
                            new_attempt_api=new_attempt_api,
                            new_delivery_client=new_delivery_client,
                            intake_api=intake_api,
                            status_board=status_board,
                            forced_shutdown=forced_shutdown,
                            pace=pace,
                            claims=claims,
                            retain_controller=retain_controller,
                        )

                        match disposition:
                            case _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL:
                                pass
                            case (
                                _controller.SelectedJobDisposition
                                .CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING
                            ):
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

        except StatusPublishError as error:
            # A second write would not repair the failed transition and could
            # replace the last truthful status with a state never reached.
            traversal_event_logging.emit(_events.StatusPublishFailed(detail=core_failure_diagnostic(error)))
            return 1
        except _run_outcome.FatalRunError as error:
            detail = (
                core_failure_diagnostic(error.__cause__)
                if type(error.__cause__) is ScientificRetryRequiresCpu else None
            )
            traversal_event_logging.emit(_events.FatalRun(
                implementation_ref=lane.identity.implementation_ref, error_reason=error.reason, detail=detail,
            ))
        except _job_feed.JobFeedError as error:
            traversal_event_logging.emit(_events.JobFeedInvalid(reason=error.reason))
        except Exception as error:
            traversal_event_logging.emit(_events.UnexpectedInternalException(
                detail=core_failure_diagnostic(error),
            ))
        else:
            continue

        try:
            status_board.publish_fatal()
        except StatusPublishError as error:
            traversal_event_logging.emit(_events.StatusPublishFailed(detail=core_failure_diagnostic(error)))
        return 1

    return 0
