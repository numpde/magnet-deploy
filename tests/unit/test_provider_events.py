"""Prove centralized provider event identity, projection, and disposition."""

from __future__ import annotations

from datetime import UTC, datetime
import unittest

import httpx

from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    StartDisposition,
    prepare_attempt_start,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import (
    AnalysisRetryStoppedByControl,
    AttemptInProgress,
    AttemptStarted,
    EventDestination,
    EventFact,
    FatalRun,
    ServerANonSuccessResponse,
    provider_event_types,
)
from magnet_provider.run_outcome import ExistingInProgress


_JOB_REF = "job:fixture"
_PROVIDER_REF = "provider:fixture"
_PROVIDER_ATTEMPT_KEY = "magnet-provider.v1:fixture"
_EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "1" * 64
_STARTED_AT = datetime(2026, 8, 3, 12, 34, 56, 123456, tzinfo=UTC)


def _receipt(disposition: StartDisposition) -> AttemptStartReceipt:
    return AttemptStartReceipt(
        provider_attempt_key=_PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
        started_at=_STARTED_AT,
        disposition=disposition,
    )


class ProviderEventProjectionTests(unittest.TestCase):
    def test_ordinary_declaration_projects_and_drops_source_objects(self) -> None:
        start = prepare_attempt_start(
            job_ref=_JOB_REF,
            provider_ref=_PROVIDER_REF,
            provider_attempt_key=_PROVIDER_ATTEMPT_KEY,
        )
        receipt = _receipt(StartDisposition.FRESH_IN_PROGRESS)

        event = AttemptStarted(start, receipt)

        self.assertEqual(event.event_code, "attempt_started")
        self.assertEqual(
            tuple((fact.name, fact.value) for fact in event.facts),
            (
                ("job_ref", _JOB_REF),
                ("provider_attempt_key", _PROVIDER_ATTEMPT_KEY),
                ("execution_attempt_ref", _EXECUTION_ATTEMPT_REF),
                ("started_at", _STARTED_AT),
            ),
        )
        self.assertFalse(hasattr(event, "start"))
        self.assertFalse(hasattr(event, "receipt"))
        self.assertFalse(hasattr(event, "__dict__"))
        with self.assertRaisesRegex(AttributeError, "immutable"):
            event.extra = start  # type: ignore[attr-defined]
        self.assertEqual(
            event.render(),
            (
                "provider_event='attempt_started'; job_ref='job:fixture'; "
                "provider_attempt_key='magnet-provider.v1:fixture'; "
                f"execution_attempt_ref='{_EXECUTION_ATTEMPT_REF}'; "
                "started_at='2026-08-03T12:34:56.123456Z'"
            ),
        )

    def test_nested_descriptor_path_uses_the_final_member_names(self) -> None:
        outcome = ExistingInProgress(
            _receipt(StartDisposition.REPLAYED_IN_PROGRESS)
        )

        event = AttemptInProgress(outcome)

        self.assertEqual(
            tuple(fact.name for fact in event.facts),
            ("provider_attempt_key", "execution_attempt_ref", "started_at"),
        )
        self.assertEqual(event.facts[0].value, _PROVIDER_ATTEMPT_KEY)
        self.assertEqual(event.facts[1].value, _EXECUTION_ATTEMPT_REF)
        self.assertIs(event.facts[2].value, _STARTED_AT)

    def test_custom_http_projection_admits_only_safe_correlation(self) -> None:
        event = ServerANonSuccessResponse.observe(
            503,
            httpx.Headers(
                [
                    ("x-request-id", "request/one"),
                    ("nmr-edge-request-id", "edge/one"),
                ]
            ),
        )

        self.assertEqual(
            tuple((fact.name, fact.value) for fact in event.facts),
            (
                ("http_status", 503),
                (
                    "server_a_request_instance",
                    "urn:nmr-api:request:request%2Fone",
                ),
                ("edge_request_id_percent_encoded", "edge%2Fone"),
            ),
        )

        duplicate = ServerANonSuccessResponse.observe(
            503,
            httpx.Headers(
                [("x-request-id", "one"), ("x-request-id", "two")]
            ),
        )
        self.assertEqual(
            tuple((fact.name, fact.value) for fact in duplicate.facts),
            (("http_status", 503),),
        )

    def test_fact_vocabulary_rejects_arbitrary_objects(self) -> None:
        with self.assertRaisesRegex(TypeError, "closed safe scalar vocabulary"):
            EventFact("unsafe", object())

        rendered = FatalRun.observe("first\nforged_event='ready'").render()
        self.assertNotIn("\n", rendered)
        self.assertIn("\\n", rendered)

    def test_identity_and_default_destination_come_from_the_class(self) -> None:
        self.assertEqual(
            AnalysisRetryStoppedByControl.event_code,
            "analysis_retry_stopped_by_control",
        )
        self.assertEqual(
            AnalysisRetryStoppedByControl._default_destination,
            EventDestination.WARNING,
        )
        catalogue = provider_event_types()
        self.assertIn(AttemptStarted, catalogue)
        self.assertEqual(len(catalogue), len(set(catalogue)))
        self.assertEqual(
            len(tuple(event_type.event_code for event_type in catalogue)),
            len({event_type.event_code for event_type in catalogue}),
        )

    def test_policy_override_is_exact_type_and_does_not_change_the_event(self) -> None:
        event = AttemptStarted(
            prepare_attempt_start(
                job_ref=_JOB_REF,
                provider_ref=_PROVIDER_REF,
                provider_attempt_key=_PROVIDER_ATTEMPT_KEY,
            ),
            _receipt(StartDisposition.FRESH_IN_PROGRESS),
        )
        policy = ProviderEventLogging.with_overrides(
            {AttemptStarted: EventDestination.WARNING}
        )

        with self.assertLogs(
            "magnet_provider.provider_event_logging",
            level="WARNING",
        ) as logs:
            policy.emit(event)

        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(logs.records[0].getMessage(), event.render())
        self.assertEqual(event.default_destination, EventDestination.INFO)


if __name__ == "__main__":
    unittest.main()
