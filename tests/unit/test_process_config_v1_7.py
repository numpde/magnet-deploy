"""Prove runtime policy decoding preserves expected implementation-ref order."""

from __future__ import annotations

import json
import unittest

from magnet_provider.process_config_v1_7 import decode_provider_policy_v1_7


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
maximum_gap_seconds = 90

[implementations.{implementation_ref}.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""


def _document(*implementation_refs: str) -> bytes:
    shared = """\
schema_id = "magnet.provider.process.config.v1-7"
product_id = "fixture"

[signing_identity]
profile = "run"
provider_ref = "provider:fixture"
credential_ref = "credential:run-fixture-ed25519"

[server_a]
origin = "https://api.example.test"
proxy_socket = "/run/provider-api/proxy.sock"
http_io_timeout_seconds = 30
retirement_seconds = 3
topology = "dev-local"

[shutdown]
drain_timeout_seconds = 330

[hello]
display_name = "Fixture provider"
description = "Fixture service"
publication_interval_seconds = 60

[delivery]
socket_path = "/run/provider-delivery/api.sock"
socket_group_id = 65531
exchange_seconds = 30
retirement_seconds = 5
"""
    return (
        shared + "".join(_lane(ref) for ref in implementation_refs)
    ).encode("utf-8")


class ProcessConfigV17Tests(unittest.TestCase):
    def test_retains_the_required_api_proxy_socket(self) -> None:
        proxy_socket = "/run/provider-api/proxy.sock"
        raw = _document("first")
        decoded = decode_provider_policy_v1_7(
            raw, expected_product_id="fixture",
            expected_implementation_refs=("first",),
        )
        self.assertEqual(decoded.shared.server_a_proxy_socket, proxy_socket)

    def test_refuses_missing_api_proxy_instead_of_selecting_direct_transport(self) -> None:
        with self.assertRaises(ValueError):
            decode_provider_policy_v1_7(
                _document("first").replace(
                    b'proxy_socket = "/run/provider-api/proxy.sock"\n', b"",
                ), expected_product_id="fixture",
                expected_implementation_refs=("first",),
            )

    def test_decoded_proxy_reaches_process_https_settings(self) -> None:
        from magnet_provider.provider_process import _load_server_https_settings

        decoded = decode_provider_policy_v1_7(
            _document("first"), expected_product_id="fixture",
            expected_implementation_refs=("first",),
        )
        settings, ca_bytes = _load_server_https_settings(decoded.shared)
        self.assertEqual(settings.proxy_socket, decoded.shared.server_a_proxy_socket)
        self.assertIsNone(ca_bytes)

    def test_refuses_api_proxy_paths_at_the_sdk_unix_socket_boundary(self) -> None:
        for proxy_socket in (
            "", "relative/proxy.sock", "/run/proxy\0.sock",
            "/tmp/" + "a" * 103, "/tmp/" + "é" * 52, 42, False,
        ):
            with self.subTest(proxy_socket=proxy_socket):
                raw = _document("first").replace(
                    b'proxy_socket = "/run/provider-api/proxy.sock"\n',
                    b"proxy_socket = "
                    + json.dumps(proxy_socket).encode("ascii") + b"\n",
                )
                expected_error = ValueError if isinstance(proxy_socket, str) else TypeError
                with self.assertRaises(expected_error):
                    decode_provider_policy_v1_7(
                        raw, expected_product_id="fixture",
                        expected_implementation_refs=("first",),
                    )

    def test_requires_explicit_api_topology_and_retirement(self) -> None:
        raw = _document("first")
        for invalid in (
            raw.replace(b'topology = "dev-local"\n', b""),
            raw.replace(b'retirement_seconds = 3\n', b""),
            raw.replace(b'topology = "dev-local"', b'topology = "run"'),
        ):
            with self.subTest(raw=invalid), self.assertRaises(ValueError):
                decode_provider_policy_v1_7(
                    invalid, expected_product_id="fixture",
                    expected_implementation_refs=("first",),
                )

    def test_decodes_reversed_tables_in_expected_ref_order(self) -> None:
        decoded = decode_provider_policy_v1_7(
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
            decoded.config_schema_id, "magnet.provider.process.config.v1-7"
        )
        self.assertEqual(decoded.signing_identity.provider_ref, "provider:fixture")
        self.assertEqual(decoded.shared.hello_display_name, "Fixture provider")
        self.assertEqual(decoded.shared.hello_publication_interval_seconds, 60.0)
        self.assertEqual(decoded.shared.delivery.endpoint.socket_group_id, 65531)
        self.assertEqual(str(decoded.shared.delivery.endpoint.socket_path), "/run/provider-delivery/api.sock")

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
                decode_provider_policy_v1_7(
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
                decode_provider_policy_v1_7(
                    malformed_lane,
                    expected_product_id=product_id,
                    expected_implementation_refs=implementation_refs,
                )


if __name__ == "__main__":
    unittest.main()
