"""Own provider event disposition and immutable logging snapshots."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
import logging
from types import MappingProxyType
from typing import Self

import magnet_provider.provider_events as _events


_LOGGER = logging.getLogger(__name__)


EventDestination = Callable[[str], None]


_DEFAULT_EVENT_LEVELS: Mapping[type[_events.ProviderEvent], int] = MappingProxyType(
    {
        _events.ProviderEndpointProblemDiagnostic: logging.DEBUG,
        _events.InterpreterEndpointFailed: logging.WARNING,
        _events.ProgressUnconfirmed: logging.WARNING,
        _events.CleanupFailed: logging.WARNING,
        _events.AttemptObservationFailed: logging.WARNING,
        _events.AttemptObservationReadFailed: logging.WARNING,
        _events.AnalysisFailurePolicyDrift: logging.WARNING,
        _events.AnalysisFailureRecoveryPending: logging.WARNING,
        _events.AnalysisRetryStarted: logging.WARNING,
        _events.RunnerGenerationRetryStarted: logging.WARNING,
        _events.AnalysisRetryKindChanged: logging.WARNING,
        _events.AnalysisRetryStoppedByControl: logging.WARNING,
        _events.AnalysisRetryBoundaryViolation: logging.ERROR,
        _events.AnalysisOutcomeInvalid: logging.ERROR,
        _events.AnalysisImplementationActivationFailed: logging.ERROR,
        _events.ProcessFailed: logging.ERROR,
        _events.StartupValidationFailed: logging.ERROR,
        _events.ProviderEndpointNonSuccessResponse: logging.INFO,
        _events.InterpreterRoute: logging.INFO,
        _events.ProgressConfirmed: logging.INFO,
        _events.AttemptStarted: logging.INFO,
        _events.AttemptCompleted: logging.INFO,
        _events.RunnerChildRetirementConfirmed: logging.INFO,
        _events.AttemptFailed: logging.INFO,
        _events.TerminalHandoffFailed: logging.ERROR,
        _events.TerminalHandoffAccepted: logging.INFO,
        _events.TerminalHandoffDelayed: logging.WARNING,
        _events.TerminalHandoffRetry: logging.WARNING,
        _events.FatalRun: logging.INFO,
        _events.StatusPublishFailed: logging.INFO,
        _events.ShutdownForced: logging.INFO,
        _events.ProviderOperationsFailed: logging.INFO,
        _events.AnalysisProcessorUnavailable: logging.INFO,
        _events.AttemptObservationUnavailable: logging.INFO,
        _events.AttemptObservationRecovered: logging.INFO,
        _events.AnalysisUnavailable: logging.INFO,
        _events.AnalysisRecovered: logging.INFO,
        _events.FeedCapacityReached: logging.INFO,
        _events.AttemptConflict: logging.INFO,
        _events.ReconciliationRequired: logging.INFO,
        _events.JobCancelled: logging.INFO,
        _events.AttemptExpired: logging.INFO,
        _events.AttemptActiveReplaySkipped: logging.INFO,
        _events.AttemptTerminalSkipped: logging.INFO,
        _events.ProviderAttemptStartFailed: logging.INFO,
        _events.ServerAUnavailable: logging.INFO,
        _events.JobFeedUnavailable: logging.INFO,
        _events.JobFeedRecovered: logging.INFO,
        _events.JobFeedInvalid: logging.INFO,
        _events.ProviderIntakeReadFailed: logging.INFO,
        _events.UnexpectedInternalException: logging.INFO,
        _events.AnalysisRetryRecovered: logging.INFO,
        _events.AnalysisRetryCancelled: logging.INFO,
        _events.ProviderHelloFailed: logging.ERROR,
        _events.ProviderHelloUnavailable: logging.INFO,
        _events.ProviderHelloRejected: logging.WARNING,
        _events.ProviderHelloPublished: logging.INFO,
        _events.StartupValidated: logging.INFO,
    }
)


def _log_at_level(level: int, message: str) -> None:
    _LOGGER.log(level, "%s", message)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEventLogging:
    """Route one complete event catalogue through a loaded policy snapshot."""

    _destinations: Mapping[
        type[_events.ProviderEvent], EventDestination
    ] = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self._destinations, Mapping):
            raise TypeError("provider event destinations must be a mapping")
        destinations = dict(self._destinations)
        if any(
            type(event_type) is not type
            or event_type not in _events.PROVIDER_EVENT_TYPES
            for event_type in destinations
        ):
            raise TypeError("provider event destination key is invalid")
        if set(destinations) != set(_events.PROVIDER_EVENT_TYPES):
            raise TypeError("provider event destinations must cover the catalogue")
        for destination in destinations.values():
            if not callable(destination):
                raise TypeError("provider event destination must be callable")
        object.__setattr__(self, "_destinations", MappingProxyType(destinations))

    @classmethod
    def load(cls) -> Self:
        return cls(
            _destinations={
                event_type: partial(_log_at_level, level)
                for event_type, level in _DEFAULT_EVENT_LEVELS.items()
            }
        )

    def emit(self, event: _events.ProviderEvent, /) -> None:
        message = _events.render_provider_event(event)
        self._destinations[type(event)](message)
