from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
import unittest

from magnet_provider.provider_policy import CapabilityLanePolicy, ProviderSharedPolicy
from magnet_provider.protocol_values import MAX_JOB_FEED_PAGE_ITEMS


class ProviderSharedPolicyTests(unittest.TestCase):
    def test_normalizes_valid_seconds(self) -> None:
        policy = _shared()

        self.assertIs(type(policy.server_a_http_io_timeout_seconds), float)
        self.assertIs(type(policy.shutdown_drain_timeout_seconds), float)

    def test_rejects_invalid_origin_and_trust_path(self) -> None:
        invalid = (("server_a_origin", " origin "), ("server_a_origin", object()))
        invalid += (("server_a_tls_ca_certificate_path", Path("relative")),)
        invalid += (("server_a_tls_ca_certificate_path", "/absolute/not-path"),)
        for field, value in invalid:
            with self.subTest(field=field), self.assertRaises((TypeError, ValueError)):
                _shared(**{field: value})

    def test_rejects_invalid_shared_seconds(self) -> None:
        invalid = (True, 0, float("inf"), float("nan"), 10**1000)
        fields = (
            "server_a_http_io_timeout_seconds",
            "shutdown_drain_timeout_seconds",
        )
        for field in fields:
            for value in invalid:
                with self.subTest(field=field, value=value):
                    with self.assertRaises((TypeError, ValueError)):
                        _shared(**{field: value})


class CapabilityLanePolicyTests(unittest.TestCase):
    def test_normalizes_valid_intervals(self) -> None:
        policy = _lane()

        for name in _INTERVAL_FIELDS:
            self.assertIs(type(getattr(policy, name)), float)

    def test_rejects_invalid_generation_scope(self) -> None:
        invalid = (
            ("generation_id", "Invalid"),
            ("not_before", datetime(2026, 1, 1)),
        )
        invalid += (
            (
                "not_before",
                datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1))),
            ),
        )
        invalid += (("not_after", datetime(2026, 1, 1, tzinfo=UTC)),)
        for field, value in invalid:
            with self.subTest(field=field), self.assertRaises((TypeError, ValueError)):
                _lane(**{field: value})

    def test_rejects_invalid_feed_bounds(self) -> None:
        invalid = (("feed_page_size", True), ("feed_page_size", 0))
        invalid += (("feed_page_size", MAX_JOB_FEED_PAGE_ITEMS + 1),)
        invalid += (("feed_maximum_pages", True), ("feed_maximum_pages", 0))
        for field, value in invalid:
            with self.subTest(field=field), self.assertRaises((TypeError, ValueError)):
                _lane(**{field: value})

    def test_rejects_invalid_intervals_and_retry_order(self) -> None:
        for field in _INTERVAL_FIELDS:
            with self.subTest(field=field), self.assertRaises((TypeError, ValueError)):
                _lane(**{field: float("inf")})
        with self.assertRaises(ValueError):
            _lane(
                analysis_unavailable_initial_retry_interval_seconds=10,
                analysis_unavailable_maximum_retry_interval_seconds=5,
            )


_INTERVAL_FIELDS = (
    "operational_poll_interval_seconds",
    "maximum_cancellation_observation_gap_seconds",
    "analysis_unavailable_initial_retry_interval_seconds",
    "analysis_unavailable_maximum_retry_interval_seconds",
)


def _shared(**changes: object) -> ProviderSharedPolicy:
    values = {
        "server_a_origin": "https://api.example.test",
        "server_a_http_io_timeout_seconds": 30,
        "server_a_tls_ca_certificate_path": None,
        "shutdown_drain_timeout_seconds": 330,
        **changes,
    }
    return ProviderSharedPolicy(**values)  # type: ignore[arg-type]


def _lane(**changes: object) -> CapabilityLanePolicy:
    values = {
        "generation_id": "test-generation",
        "not_before": datetime(2026, 1, 1, tzinfo=UTC),
        "not_after": None,
        "feed_page_size": 50,
        "feed_maximum_pages": 2,
        "operational_poll_interval_seconds": 5,
        "maximum_cancellation_observation_gap_seconds": 45,
        "analysis_unavailable_initial_retry_interval_seconds": 5,
        "analysis_unavailable_maximum_retry_interval_seconds": 60,
        **changes,
    }
    return CapabilityLanePolicy(**values)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
