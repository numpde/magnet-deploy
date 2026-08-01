"""Prove the default product binds one resource-free configuration bundle."""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch, sentinel

from magnet_provider.analysis_implementation import (
    AnalysisImplementationPreparationError,
)
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_IMPLEMENTATION
from magnet_provider_products.default import PRODUCT


_POLICY = Path("/reviewed-root/config/provider.toml.example").read_bytes()
_E01_CONFIG = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/provider/e01.toml.example"
).read_bytes()


class DefaultProviderConfigTests(unittest.TestCase):
    def test_product_selects_the_e01_authority_by_identity(self) -> None:
        self.assertEqual(PRODUCT.implementations, (E01_IMPLEMENTATION,))
        self.assertIs(PRODUCT.implementations[0], E01_IMPLEMENTATION)

    def test_decode_is_resource_free(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            side_effect=AssertionError("decode read binding document"),
        ):
            plan = PRODUCT.decode_config(_POLICY)

        self.assertEqual(plan.config_schema_id, "magnet.provider.process.config.v1-2")
        self.assertIs(plan.lanes[0].implementation, E01_IMPLEMENTATION)

    def test_implementation_reads_and_prepares_its_e01_document(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_E01_CONFIG,
        ) as read, patch.object(
            e01_binding, "_endpoint_specs", return_value=(sentinel.endpoint,)
        ):
            E01_IMPLEMENTATION.prepare()

        read.assert_called_once_with(
            Path("/run/config/magnet-provider/implementations/e01.toml"),
            maximum_bytes=8192,
        )

    def test_implementation_redacts_invalid_e01_document(self) -> None:
        private = b'private_path = "/secret/config.toml"'
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=private,
        ):
            with self.assertRaises(AnalysisImplementationPreparationError) as raised:
                E01_IMPLEMENTATION.prepare()

        self.assertEqual(raised.exception.stage, "binding_config")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn("secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
