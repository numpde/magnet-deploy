from __future__ import annotations

from dataclasses import replace
import unittest

from magnet_provider.provider_product import ProviderProduct
from magnet_provider.startup_documents import CapabilityProcessConfig
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default import PRODUCT, _legacy_e01_config


def _legacy_config() -> CapabilityProcessConfig:
    return CapabilityProcessConfig(
        runner_startup_timeout_seconds=11,
        runner_request_timeout_seconds=13,
        interpreter_request_timeout_seconds=17,
        interpreter_turn_timeout_seconds=37,
        interpretation_timeout_seconds=41,
    )


class DefaultProviderProductTests(unittest.TestCase):
    def test_selects_the_exact_e01_capability(self) -> None:
        self.assertIs(type(PRODUCT), ProviderProduct)
        self.assertEqual(PRODUCT.capabilities, (E01_CAPABILITY,))
        self.assertIs(PRODUCT.capabilities[0], E01_CAPABILITY)

    def test_projects_every_legacy_e01_policy_fact(self) -> None:
        binding = _legacy_e01_config(_legacy_config())

        self.assertEqual(binding.runner.startup_timeout_seconds, 11)
        self.assertEqual(binding.runner.request_timeout_seconds, 13)
        self.assertEqual(binding.interpreter.call_policy.request_timeout_seconds, 17)
        self.assertEqual(binding.interpreter.call_policy.turn_timeout_seconds, 37)
        self.assertEqual(binding.interpreter.interpretation_timeout_seconds, 41)

    def test_bounds_invalid_legacy_e01_policy_evidence(self) -> None:
        invalid = replace(_legacy_config(), interpreter_turn_timeout_seconds=17)

        with self.assertRaises(ValueError) as raised:
            _legacy_e01_config(invalid)
        self.assertEqual(
            str(raised.exception),
            "provider configuration E01 policy is invalid",
        )


if __name__ == "__main__":
    unittest.main()
