"""Prove generic policy binds capabilities in static product order."""

from __future__ import annotations

import unittest

from magnet_provider.process_config_v1_2 import decode_provider_policy_v1_2


def _lane(key: str) -> str:
    return f"""
[capabilities.{key}]
operational_poll_interval_seconds = 5

[capabilities.{key}.run_generation]
id = "{key}-generation"
not_before = 2026-07-17T00:00:00Z

[capabilities.{key}.feed]
page_size = 50
maximum_pages = 2

[capabilities.{key}.attempt_observation]
maximum_gap_seconds = 45

[capabilities.{key}.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""


def _document(*keys: str) -> bytes:
    shared = """\
schema_id = "magnet.provider.process.config.v1-2"
product_id = "fixture"

[server_a]
origin = "https://api.example.test"
http_io_timeout_seconds = 30

[shutdown]
drain_timeout_seconds = 330
"""
    return (shared + "".join(_lane(key) for key in keys)).encode("utf-8")


class ProcessConfigV12Tests(unittest.TestCase):
    def test_binds_reversed_tables_in_static_product_order(self) -> None:
        decoded = decode_provider_policy_v1_2(
            _document("second", "first"),
            expected_product_id="fixture",
            expected_capability_keys=("first", "second"),
        )

        self.assertEqual(
            tuple(key for key, _policy in decoded.lanes),
            ("first", "second"),
        )
        self.assertEqual(
            tuple(policy.generation_id for _key, policy in decoded.lanes),
            ("first-generation", "second-generation"),
        )

    def test_rejects_product_and_capability_set_drift(self) -> None:
        cases = (
            ("other", ("first",), "product_id"),
            ("fixture", ("first", "missing"), "capability keys"),
            ("fixture", (), "capability keys"),
        )
        for product_id, keys, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                decode_provider_policy_v1_2(
                    _document("first"),
                    expected_product_id=product_id,
                    expected_capability_keys=keys,
                )


if __name__ == "__main__":
    unittest.main()
