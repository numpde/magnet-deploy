"""Pin the generic, product-bound process configuration v1-2 contract."""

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

    def test_capability_set_drift_precedes_unselected_lane_semantics(self) -> None:
        raw = _document("first") + b"""
[capabilities.extra]
unreviewed = true
"""

        with self.assertRaisesRegex(ValueError, "capability keys"):
            decode_provider_policy_v1_2(
                raw,
                expected_product_id="fixture",
                expected_capability_keys=("first",),
            )

    def test_selected_lane_errors_follow_static_product_order(self) -> None:
        for keys in (("first", "second"), ("second", "first")):
            raw = _document(*keys).replace(
                b'id = "first-generation"', b"id = true"
            ).replace(b"page_size = 50", b"page_size = true", 1)
            with self.subTest(keys=keys), self.assertRaisesRegex(
                ValueError, "generation_id"
            ):
                decode_provider_policy_v1_2(
                    raw,
                    expected_product_id="fixture",
                    expected_capability_keys=("first", "second"),
                )

    def test_projects_optional_trust_and_generation_bounds(self) -> None:
        raw = _document("first").replace(
            b"http_io_timeout_seconds = 30",
            b"http_io_timeout_seconds = 30\n"
            b'tls_ca_certificate_path = "/run/config/ca.pem"',
        ).replace(
            b"not_before = 2026-07-17T00:00:00Z",
            b"not_before = 2026-07-17T00:00:00Z\n"
            b"not_after = 2026-07-18T00:00:00Z",
        )

        decoded = decode_provider_policy_v1_2(
            raw,
            expected_product_id="fixture",
            expected_capability_keys=("first",),
        )

        self.assertEqual(
            str(decoded.shared.server_a_tls_ca_certificate_path),
            "/run/config/ca.pem",
        )
        self.assertIsNotNone(decoded.require_lane_policy("first").not_after)

    def test_rejects_untrimmed_or_relative_trust_paths(self) -> None:
        for path in ("relative.pem", "/run/config/ca.pem "):
            raw = _document("first").replace(
                b"http_io_timeout_seconds = 30",
                (
                    "http_io_timeout_seconds = 30\n"
                    f'tls_ca_certificate_path = "{path}"'
                ).encode(),
            )
            with self.subTest(path=path), self.assertRaises(ValueError):
                decode_provider_policy_v1_2(
                    raw,
                    expected_product_id="fixture",
                    expected_capability_keys=("first",),
                )

    def test_rejects_binding_specific_or_unknown_lane_fields(self) -> None:
        for field in ("runner = true", "interpreter = true", "unknown = true"):
            raw = _document("first").replace(
                b"operational_poll_interval_seconds = 5",
                f"operational_poll_interval_seconds = 5\n{field}".encode(),
            )
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError,
                "capability has invalid fields",
            ):
                decode_provider_policy_v1_2(
                    raw,
                    expected_product_id="fixture",
                    expected_capability_keys=("first",),
                )


if __name__ == "__main__":
    unittest.main()
