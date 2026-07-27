"""Prove the default product bridges v1 and v1-2 without hidden effects."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch, sentinel

from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityPreparationError,
)
from magnet_provider.controller import AnalysisFailurePolicy, AnalysisFailureRule
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default import PRODUCT


_V1 = Path("/reviewed-root/config/provider.toml.example").read_bytes()
_V1_2 = b"""\
schema_id = "magnet.provider.process.config.v1-2"
product_id = "default"

[server_a]
origin = "https://api.example.test"
http_io_timeout_seconds = 30

[shutdown]
drain_timeout_seconds = 330

[capabilities.e01]
operational_poll_interval_seconds = 5

[capabilities.e01.run_generation]
id = "test-generation"
not_before = 2026-07-17T00:00:00Z

[capabilities.e01.feed]
page_size = 50
maximum_pages = 2

[capabilities.e01.attempt_observation]
maximum_gap_seconds = 45

[capabilities.e01.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""
_E01_V1 = b"""\
schema_id = "magnet.provider.binding.e01.config.v1"

[runner]
startup_timeout_seconds = 45
request_timeout_seconds = 300

[interpreter]
request_timeout_seconds = 25
turn_timeout_seconds = 60
interpretation_timeout_seconds = 240
"""


def _contract() -> AnalysisContract:
    return AnalysisContract(
        result_schema_id=E01_CAPABILITY.result_schema_id,
        maximum_result_bytes=E01_CAPABILITY.maximum_result_bytes,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
    )


class DefaultProviderConfigBridgeTests(unittest.TestCase):
    def test_retains_the_legacy_v1_decoder_and_schema_identity(self) -> None:
        plan = PRODUCT.decode_config(
            _V1,
            maximum_shutdown_drain_seconds=330,
        )

        self.assertEqual(plan.config_schema_id, "magnet.provider.process.config.v1")
        self.assertIs(plan.lanes[0].definition, E01_CAPABILITY)

    def test_v1_2_decode_is_resource_free(self) -> None:
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            side_effect=AssertionError("decode read binding document"),
        ):
            plan = PRODUCT.decode_config(
                _V1_2,
                maximum_shutdown_drain_seconds=330,
            )

        self.assertEqual(plan.config_schema_id, "magnet.provider.process.config.v1-2")
        self.assertIs(plan.lanes[0].definition, E01_CAPABILITY)
        self.assertTrue(callable(plan.lanes[0].prepare_binding))

    def test_v1_2_lane_reads_and_prepares_its_e01_document(self) -> None:
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            return_value=_E01_V1,
        ) as read, patch.object(
            e01_binding, "_endpoint_specs", return_value=(sentinel.endpoint,)
        ):
            lane, = PRODUCT.decode_config(
                _V1_2, maximum_shutdown_drain_seconds=330
            ).lanes
            contract = _contract()
            prepared = lane.prepare_binding(contract)

        read.assert_called_once_with(
            Path("/run/config/magnet-provider/capabilities/e01.toml"),
            maximum_bytes=8192,
        )
        self.assertIs(prepared.identity, E01_CAPABILITY.identity)
        self.assertIs(prepared.analysis_contract, contract)

    def test_v1_2_lane_redacts_invalid_e01_document(self) -> None:
        private = b'private_path = "/secret/config.toml"'
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            return_value=private,
        ):
            lane, = PRODUCT.decode_config(
                _V1_2, maximum_shutdown_drain_seconds=330
            ).lanes
            with self.assertRaises(CapabilityPreparationError) as raised:
                lane.prepare_binding(_contract())

        self.assertEqual(raised.exception.stage, "binding_config")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn("secret", str(raised.exception))

if __name__ == "__main__":
    unittest.main()
