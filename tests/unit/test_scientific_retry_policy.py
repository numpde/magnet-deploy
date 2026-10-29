"""Validate the explicit, bounded E01 and E02 scientific retry policy."""

from pathlib import Path
import unittest

from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2


class ScientificRetryPolicyTests(unittest.TestCase):
    def test_model_configs_retain_zero_or_one_and_refuse_other_values(self):
        root = Path("/reviewed-root/models")
        for name, filename, parse in (
            ("e_01_jvae_nmrexp", "e01.toml.example", parse_e01_binding_config_v2),
            ("e_02_ch_nmrexp", "e02.toml.example", parse_binding_config_v2),
        ):
            with self.subTest(model=name):
                raw = (root / name / "provider" / filename).read_bytes()
                self.assertEqual(parse(raw).max_retries, 0)
                self.assertEqual(parse(raw.replace(b"max_retries = 0", b"max_retries = 1")).max_retries, 1)
                for invalid in (b"2", b"true", b"-1", b'"1"'):
                    with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                        parse(raw.replace(b"max_retries = 0", b"max_retries = " + invalid))
                self.assertNotIn("PRIVATE_MARKER", core_failure_diagnostic(ValueError("PRIVATE_MARKER")))


if __name__ == "__main__":
    unittest.main()
