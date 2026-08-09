"""Own deferred process-side control for one selected-Job lifecycle.

The selected-Job owner passes these methods to the focused observation,
analysis, and terminal-delivery mechanisms.  Some control failures are retained
instead of raised immediately so an already-started Attempt can first reach the
safest available lifecycle classification.  The selected-Job owner consumes
that retained failure; the feed owner never inspects this object.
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
from magnet_provider.terminal_intent import TerminalIntentUnavailable


class TerminalRetryCutoff(RuntimeError):
    """Forced process cutoff interrupted durable terminal retry."""


@dataclass(slots=True, eq=False, kw_only=True)
class SelectedJobControl:
    """Retain one selection's health, pacing, and deferred control failures."""

    identity: AnalysisImplementationIdentity
    event_logging: ProviderEventLogging = field(repr=False)
    status_board: AnalysisLaneControlStatusBoard = field(repr=False)
    policy: AnalysisLanePolicy = field(repr=False)
    pace: ProviderPace = field(repr=False)
    _terminal_retry_error: Exception | None = field(
        init=False, default=None, repr=False
    )
    _operation_control_error: Exception | None = field(
        init=False, default=None, repr=False
    )
    _announced_terminal_retry_events: set[type[_events.ProviderEvent]] = field(
        init=False, default_factory=set, repr=False
    )
    _attempt_observation_unready: bool = field(
        init=False, default=False, repr=False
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
    def terminal_retry_error(self) -> Exception | None:
        return self._terminal_retry_error

    @property
    def operation_control_error(self) -> Exception | None:
        return self._operation_control_error

    def _retain_operation_control_error(self, error: Exception) -> None:
        # Preserve the first local control failure.  Later availability or
        # pacing effects may still let the Attempt reach reconciliation or a
        # terminal result, but they must not replace the original process fact.
        if self._operation_control_error is None:
            self._operation_control_error = error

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

    async def wait_before_start_redelivery(self) -> bool:
        try:
            return not await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
            )
        except Exception as error:
            self._retain_operation_control_error(error)
            return False

    async def wait_before_attempt_observation(self) -> bool:
        try:
            # ``None`` makes this a delay rather than a graceful-stop-aware
            # admission wait.  Once an Attempt has started, graceful drain must
            # not abandon its ownership campaign.
            return not await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
            )
        except Exception as error:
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
            return not await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
            )
        except Exception as error:
            self._terminal_retry_error = error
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
            if await call_provider_pace(
                self.pace,
                None,
                self.policy.operational_poll_interval_seconds,
            ):
                raise TerminalRetryCutoff
            return True
        except TerminalRetryCutoff:
            raise
        except Exception as error:
            self._terminal_retry_error = error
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
                raise TerminalRetryCutoff
            return True
        except TerminalRetryCutoff:
            raise
        except Exception as error:
            self._terminal_retry_error = error
            return False
