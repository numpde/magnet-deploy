"""Admit only the implemented single-execution policy for E01 and E02."""

from pathlib import Path
import unittest

from magnet_provider.analysis_implementation import ScientificRetryNotImplemented
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2


class ScientificRetryPolicyTests(unittest.TestCase):
    def test_model_configs_admit_zero_and_refuse_unimplemented_retry(self):
        root = Path("/reviewed-root/models")
        for name, filename, parse in (
            ("e_01_jvae_nmrexp", "e01.toml.example", parse_e01_binding_config_v2),
            ("e_02_ch_nmrexp", "e02.toml.example", parse_binding_config_v2),
        ):
            with self.subTest(model=name):
                raw = (root / name / "provider" / filename).read_bytes()
                parse(raw)
                with self.assertRaises(ScientificRetryNotImplemented) as caught:
                    parse(raw.replace(b"max_retries = 0", b"max_retries = 1"))
                self.assertIsInstance(caught.exception, NotImplementedError)
                self.assertIn("scientific_retry.max_retries=1", core_failure_diagnostic(caught.exception))
                self.assertNotIn("PRIVATE_MARKER", core_failure_diagnostic(NotImplementedError("PRIVATE_MARKER")))
                for invalid in (b"true", b"-1", b'"1"'):
                    with self.assertRaises(ValueError):
                        parse(raw.replace(b"max_retries = 0", b"max_retries = " + invalid))


if __name__ == "__main__":
    unittest.main()
