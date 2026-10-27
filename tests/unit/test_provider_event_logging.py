from __future__ import annotations

import logging
from unittest.mock import patch
import unittest

import magnet_provider.provider_events as events
from magnet_provider.provider_event_logging import (
    _DEFAULT_EVENT_LEVELS,
    ProviderEventLogging,
)


_DEBUG_EVENTS = {events.ProviderEndpointProblemDiagnostic}
_WARNING_EVENTS = {
    events.ProviderHelloRejected,
    events.TerminalHandoffDelayed,
    events.TerminalHandoffRetry,
    events.InterpreterEndpointFailed,
    events.ProgressUnconfirmed,
    events.CleanupFailed,
    events.AttemptObservationFailed,
    events.AttemptObservationReadFailed,
    events.AnalysisFailurePolicyDrift,
    events.AnalysisFailureRecoveryPending,
    events.AnalysisRetryStarted,
    events.RunnerGenerationRetryStarted,
    events.AnalysisRetryKindChanged,
    events.AnalysisRetryStoppedByControl,
}
_ERROR_EVENTS = {
    events.TerminalHandoffFailed,
    events.AnalysisRetryBoundaryViolation,
    events.AnalysisOutcomeInvalid,
    events.AnalysisImplementationActivationFailed,
    events.ProcessFailed,
    events.ProviderHelloFailed,
    events.StartupValidationFailed,
}


def _destinations(destination: object) -> dict[type[events.ProviderEvent], object]:
    return {
        event_type: destination
        for event_type in events.PROVIDER_EVENT_TYPES
    }


class ProviderEventLoggingTests(unittest.TestCase):
    def test_default_disposition_is_complete_and_exact(self) -> None:
        self.assertEqual(
            set(_DEFAULT_EVENT_LEVELS),
            set(events.PROVIDER_EVENT_TYPES),
        )
        for event_type in events.PROVIDER_EVENT_TYPES:
            if event_type in _DEBUG_EVENTS:
                expected = logging.DEBUG
            elif event_type in _WARNING_EVENTS:
                expected = logging.WARNING
            elif event_type in _ERROR_EVENTS:
                expected = logging.ERROR
            else:
                expected = logging.INFO
            self.assertEqual(_DEFAULT_EVENT_LEVELS[event_type], expected)

    def test_load_is_no_io_and_returns_immutable_snapshot(self) -> None:
        with patch("builtins.open", side_effect=AssertionError("unexpected I/O")):
            event_logging = ProviderEventLogging.load()
        with self.assertRaises(TypeError):
            event_logging._destinations[events.StatusPublishFailed] = print

    def test_emit_selects_exact_type_and_exact_renderer_text(self) -> None:
        status_messages: list[str] = []
        hello_messages: list[str] = []
        destinations = _destinations(lambda _message: None)
        destinations[events.StatusPublishFailed] = status_messages.append
        destinations[events.ProviderHelloUnavailable] = hello_messages.append
        event_logging = ProviderEventLogging(_destinations=destinations)

        status = events.StatusPublishFailed(detail="Fixture status error.")
        hello = events.ProviderHelloUnavailable(detail="HTTP 503.")
        event_logging.emit(status)
        event_logging.emit(hello)

        self.assertEqual(status_messages, [events.render_provider_event(status)])
        self.assertEqual(hello_messages, [events.render_provider_event(hello)])

    def test_snapshot_rejects_missing_foreign_and_noncallable_destinations(self) -> None:
        complete = _destinations(lambda _message: None)
        missing = dict(complete)
        missing.pop(events.StatusPublishFailed)
        foreign = dict(complete)
        foreign[object] = lambda _message: None
        noncallable = dict(complete)
        noncallable[events.StatusPublishFailed] = object()
        for destinations in (missing, foreign, noncallable):
            with self.subTest(destinations=destinations):
                with self.assertRaises(TypeError):
                    ProviderEventLogging(_destinations=destinations)
        with self.assertRaises(TypeError):
            ProviderEventLogging(  # type: ignore[arg-type]
                _destinations=list(complete.items())
            )

    def test_wrong_event_is_rejected_before_destination_invocation(self) -> None:
        calls: list[str] = []
        event_logging = ProviderEventLogging(
            _destinations=_destinations(calls.append)
        )
        with self.assertRaises(events.ProviderEventError) as raised:
            event_logging.emit(object())  # type: ignore[arg-type]
        self.assertEqual(raised.exception.reason, "event_type")
        self.assertEqual(calls, [])

    def test_destination_exception_propagates_unchanged(self) -> None:
        failure = RuntimeError("destination failed")

        def fail(_message: str) -> None:
            raise failure

        event_logging = ProviderEventLogging(_destinations=_destinations(fail))
        with self.assertRaises(RuntimeError) as raised:
            event_logging.emit(events.StatusPublishFailed(detail="Fixture status error."))
        self.assertIs(raised.exception, failure)

    def test_loaded_destination_uses_existing_logger_and_exact_level(self) -> None:
        with self.assertLogs(
            "magnet_provider.provider_event_logging", logging.DEBUG
        ) as logs:
            loaded = ProviderEventLogging.load()
            loaded.emit(events.ProviderEndpointProblemDiagnostic(
                operation="execution_attempt_start",
                http_status=500,
                problem_code="code",
                problem_detail="detail",
            ))
            loaded.emit(events.StatusPublishFailed(detail="Fixture status error."))
        self.assertEqual(
            [(record.levelno, record.getMessage()) for record in logs.records],
            [
                (
                    logging.DEBUG,
                    "provider_event='provider_endpoint_problem_diagnostic'; "
                    "http_status=500; operation='execution_attempt_start'; api_problem_diagnostic.code='code'; "
                    "api_problem_diagnostic.detail='detail'",
                ),
                (logging.INFO, "provider_event='status_publish_failed'; detail='Fixture status error.'"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
