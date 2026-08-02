"""Prove generic policy decoding preserves expected implementation-ref order."""

from __future__ import annotations

import unittest

from magnet_provider.process_config_v1_2 import decode_provider_policy_v1_2


def _lane(implementation_ref: str) -> str:
    return f"""
[implementations.{implementation_ref}]
operational_poll_interval_seconds = 5

[implementations.{implementation_ref}.run_generation]
id = "{implementation_ref}-generation"
not_before = 2026-07-17T00:00:00Z

[implementations.{implementation_ref}.feed]
page_size = 50
maximum_pages = 2

[implementations.{implementation_ref}.attempt_observation]
maximum_gap_seconds = 45

[implementations.{implementation_ref}.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""


def _document(*implementation_refs: str) -> bytes:
    shared = """\
schema_id = "magnet.provider.process.config.v1-2"
product_id = "fixture"

[server_a]
origin = "https://api.example.test"
http_io_timeout_seconds = 30

[shutdown]
drain_timeout_seconds = 330

[hello]
display_name = "Fixture provider"
description = "Fixture service"
publication_interval_seconds = 60
"""
    return (
        shared + "".join(_lane(ref) for ref in implementation_refs)
    ).encode("utf-8")


class ProcessConfigV12Tests(unittest.TestCase):
    def test_decodes_reversed_tables_in_expected_ref_order(self) -> None:
        decoded = decode_provider_policy_v1_2(
            _document("second", "first"),
            expected_product_id="fixture",
            expected_implementation_refs=("first", "second"),
        )

        self.assertEqual(
            tuple(
                (implementation_ref, policy.generation_id)
                for implementation_ref, policy in decoded.implementation_policies
            ),
            (
                ("first", "first-generation"),
                ("second", "second-generation"),
            ),
        )
        self.assertEqual(
            decoded.config_schema_id, "magnet.provider.process.config.v1-2"
        )
        self.assertEqual(decoded.shared.hello_display_name, "Fixture provider")
        self.assertEqual(decoded.shared.hello_publication_interval_seconds, 60.0)

    def test_rejects_product_and_implementation_set_drift(self) -> None:
        cases = (
            ("other", ("first",), "product_id"),
            ("fixture", ("first", "missing"), "implementation refs"),
            ("fixture", (), "implementation refs"),
        )
        for product_id, implementation_refs, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                decode_provider_policy_v1_2(
                    _document("first"),
                    expected_product_id=product_id,
                    expected_implementation_refs=implementation_refs,
                )

    def test_rejects_product_drift_before_interpreting_lane_bodies(self) -> None:
        malformed_lane = _document("first").replace(
            b"operational_poll_interval_seconds = 5",
            b'operational_poll_interval_seconds = "invalid"',
        )
        cases = (
            ("other", ("first",), "product_id"),
            ("fixture", ("missing",), "implementation refs"),
        )

        for product_id, implementation_refs, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                decode_provider_policy_v1_2(
                    malformed_lane,
                    expected_product_id=product_id,
                    expected_implementation_refs=implementation_refs,
                )


if __name__ == "__main__":
    unittest.main()
