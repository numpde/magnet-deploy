"""Prove the default product binds one resource-free configuration bundle."""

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
from magnet_provider_products.default import DEFAULT_REGISTRATION, PRODUCT


_POLICY = Path("/reviewed-root/config/provider.toml.example").read_bytes()
_E01_CONFIG = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/provider/e01.toml.example"
).read_bytes()


def _contract() -> AnalysisContract:
    return AnalysisContract(
        result_schema_id=E01_CAPABILITY.result_schema_id,
        maximum_result_bytes=E01_CAPABILITY.maximum_result_bytes,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
    )


class DefaultProviderConfigTests(unittest.TestCase):
    def test_decode_is_resource_free(self) -> None:
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            side_effect=AssertionError("decode read binding document"),
        ):
            plan = PRODUCT.decode_config(_POLICY)

        self.assertEqual(plan.config_schema_id, "magnet.provider.process.config.v1-2")
        self.assertIs(plan.lanes[0].registration, DEFAULT_REGISTRATION)
        self.assertIs(plan.lanes[0].registration.definition, E01_CAPABILITY)
        self.assertTrue(callable(plan.lanes[0].registration.prepare_binding))

    def test_rejects_the_retired_process_schema(self) -> None:
        retired = _POLICY.replace(b"config.v1-2", b"config.v1")

        with self.assertRaisesRegex(ValueError, "schema_id is not supported"):
            PRODUCT.decode_config(retired)

    def test_lane_reads_and_prepares_its_e01_document(self) -> None:
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            return_value=_E01_CONFIG,
        ) as read, patch.object(
            e01_binding, "_endpoint_specs", return_value=(sentinel.endpoint,)
        ):
            lane, = PRODUCT.decode_config(_POLICY).lanes
            contract = _contract()
            prepared = lane.registration.prepare_binding(contract)

        read.assert_called_once_with(
            Path("/run/config/magnet-provider/capabilities/e01.toml"),
            maximum_bytes=8192,
        )
        self.assertIs(prepared.identity, E01_CAPABILITY.identity)
        self.assertIs(prepared.analysis_contract, contract)

    def test_lane_redacts_invalid_e01_document(self) -> None:
        private = b'private_path = "/secret/config.toml"'
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            return_value=private,
        ):
            lane, = PRODUCT.decode_config(_POLICY).lanes
            with self.assertRaises(CapabilityPreparationError) as raised:
                lane.registration.prepare_binding(_contract())

        self.assertEqual(raised.exception.stage, "binding_config")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
