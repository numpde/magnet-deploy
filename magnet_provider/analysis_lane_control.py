"""Own scientific availability and retry pacing for one selected Job.

Keep the first reporting or pacing failure for the selected-Job controller.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
import magnet_provider.provider_events as _events
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    require_provider_pace,
)
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import (
    AnalysisLaneControlStatusBoard,
    require_analysis_lane_control_status_board,
)


@dataclass(slots=True, eq=False, kw_only=True)
class SelectedJobControl:
    """Retain one selection's health, pacing, and deferred control failures."""

    identity: AnalysisImplementationIdentity
    event_logging: ProviderEventLogging = field(repr=False)
    status_board: AnalysisLaneControlStatusBoard = field(repr=False)
    policy: AnalysisLanePolicy = field(repr=False)
    pace: ProviderPace = field(repr=False)
    _operation_control_error: Exception | None = field(
        init=False, default=None, repr=False
    )
    _analysis_unready: bool = field(init=False, default=False, repr=False)
    _analysis_retry_count: int = field(init=False, default=0, repr=False)
    _next_analysis_retry_interval: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.identity) is not AnalysisImplementationIdentity:
            raise TypeError("analysis implementation identity is invalid")
        if type(self.event_logging) is not ProviderEventLogging:
            raise TypeError("provider event logging is invalid")
        self.status_board = require_analysis_lane_control_status_board(
            self.status_board
        )
        if type(self.policy) is not AnalysisLanePolicy:
            raise TypeError("analysis lane policy is invalid")
        self.pace = require_provider_pace(self.pace)
        self._next_analysis_retry_interval = (
            self.policy.analysis_unavailable_initial_retry_interval_seconds
        )


    @property
    def operation_control_error(self) -> Exception | None:
        return self._operation_control_error

    def _retain_operation_control_error(self, error: Exception) -> None:
        # Preserve the first local control failure.  Later availability or
        # pacing effects may still let the Attempt reach reconciliation or a
        # terminal result, but they must not replace the original process fact.
        if self._operation_control_error is None:
            self._operation_control_error = error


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
            # If recovery publication failed, returning the observed availability
            # lets analysis finish classification before the owner raises the
            # retained control failure.  Returning False here would manufacture
            # analysis indeterminacy from a local status-publication defect.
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
