"""Own the paced processor-readiness campaign shared by lane operations.

This campaign is deliberately separate from the immediate readiness check at
Attempt admission.  The campaign establishes an operational health fact and may
wait for recovery; the admission check proves the processor is still ready at
the last reversible point before the Attempt-start mutation.
"""

from __future__ import annotations

import magnet_provider.provider_events as _events
import magnet_provider.run_outcome as _run_outcome
from magnet_provider.analysis_lane import RunningAnalysisLane
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_pacing import ProviderPace, call_provider_pace
from magnet_provider.provider_status import AnalysisLaneStatusBoard
from magnet_provider.runner_session import ScientificRetryRequiresCpu


async def wait_for_processor_ready(
    lane: RunningAnalysisLane,
    *,
    event_logging: ProviderEventLogging,
    starts_unavailable: bool,
    status_board: AnalysisLaneStatusBoard,
    pace: ProviderPace,
) -> bool:
    """Publish processor health and wait until this lane can admit work.

    ``starts_unavailable`` means the caller already received a false readiness
    result and therefore must publish that fact before the first paced probe.
    This function performs no Server A mutation and owns no selected-Job state.
    """

    stop_event = status_board.stop_event
    if not starts_unavailable and stop_event.is_set():
        return False

    poll_interval = lane.configured.policy.operational_poll_interval_seconds
    unavailability_reported = False

    def publish_unavailable() -> None:
        nonlocal unavailability_reported
        if not unavailability_reported:
            event_logging.emit(
                _events.AnalysisProcessorUnavailable(
                    implementation_ref=lane.identity.implementation_ref,
                    analysis_kind_ref=lane.identity.analysis_kind_ref,
                )
            )
            unavailability_reported = True
        status_board.set_processor_ready(lane.identity.implementation_ref, False)

    if starts_unavailable:
        publish_unavailable()
        if await call_provider_pace(pace, stop_event, poll_interval):
            return False

    while not stop_event.is_set():
        try:
            processor_ready = await lane.processor.ensure_ready()
        except ScientificRetryRequiresCpu as error:
            raise _run_outcome.FatalRunError("scientific_retry_requires_cpu") from error
        except Exception:
            raise _run_outcome.FatalRunError(
                "analysis_processor_readiness_exception"
            ) from None
        if type(processor_ready) is not bool:
            raise _run_outcome.FatalRunError("analysis_processor_readiness_result")
        if stop_event.is_set():
            return False
        if processor_ready:
            status_board.set_processor_ready(lane.identity.implementation_ref, True)
            return True
        publish_unavailable()
        if await call_provider_pace(pace, stop_event, poll_interval):
            return False

    return False
