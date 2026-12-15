"""Retain bounded scientific input diagnostics without echoing source text."""

import unittest

from magnet_provider_bindings.e_01_jvae_nmrexp.provider_input import admit_provider_input
from magnet_provider_bindings.e_02_ch_nmrexp.provider_input import admit_source_text as admit_e02
from magnet_provider_bindings.g_01_nmr_forward.provider_input import admit_source_text as admit_g01


class SourceDiagnosticTests(unittest.TestCase):
    def test_specific_evidence_survives_policy_without_copying_source(self):
        for admit in (
            admit_provider_input,
            admit_e02,
            admit_g01,
        ):
            for source, facts in (
                ("é" * 8193, ("16386", "16384", "UTF-8")),
                ("confidential\rtext", ("U+000D", "13")),
                ("confidential\u200btext", ("U+200B", "13")),
                ("", ("empty",)),
                ("confidential\ud800text", ("UTF-8", "U+D800", "position 13")),
            ):
                with self.subTest(admit=admit.__module__, facts=facts):
                    with self.assertRaises(ValueError) as caught:
                        admit(source)
                    message = str(caught.exception)
                    for fact in facts:
                        self.assertIn(fact, message)
                    self.assertNotIn("confidential", message)
                    message.encode("utf-8", errors="strict")
