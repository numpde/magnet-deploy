"""Report a reached Job feed page limit and wait for the provider to stop."""

from __future__ import annotations

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
import magnet_provider.job_feed as _job_feed
from magnet_provider.provider_status import (
    AnalysisLaneHoldStatusBoard,
    ProviderHoldStatus,
    require_analysis_lane_hold_status_board,
)


def report_analysis_lane_hold(
    outcome: _job_feed.JobFeedPageBudgetReached,
    /,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> ProviderHoldStatus:
    if type(identity) is not AnalysisImplementationIdentity:
        raise TypeError("Cannot hold the analysis lane: a configured implementation identity is required.")
    if type(event_logging) is not ProviderEventLogging:
        raise TypeError("Cannot report the feed limit: provider event logging is required.")
    if type(outcome) is not _job_feed.JobFeedPageBudgetReached:
        raise TypeError("Cannot hold the analysis lane: its Job feed page limit must have been reached.")

    event_logging.emit(_events.FeedCapacityReached(
        has_provider_execution_attempt=outcome.has_provider_execution_attempt,
    ))
    return ProviderHoldStatus.FEED_CAPACITY


async def hold_analysis_lane(
    status_board: AnalysisLaneHoldStatusBoard,
    outcome: _job_feed.JobFeedPageBudgetReached,
    /,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> int:
    status_board = require_analysis_lane_hold_status_board(status_board)
    status = report_analysis_lane_hold(
        outcome,
        identity=identity,
        event_logging=event_logging,
    )
    status_board.set_hold(
        implementation_ref=identity.implementation_ref,
        status=status,
    )
    await status_board.stop_event.wait()
    return 1
