"""Trace safe admission evidence through each implementation's publication policy."""

import unittest

from magnet_provider.analysis_contract import ClassifiedAnalysisFailure
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp.provider_input import admit_provider_input
from magnet_provider_bindings.e_02_ch_nmrexp.provider_input import admit_source_text as admit_e02
from magnet_provider_bindings.g_01_nmr_forward.provider_input import admit_source_text as admit_g01
from magnet_provider_bindings.e_01_jvae_nmrexp import analysis_failure_policy as e01
from magnet_provider_bindings.e_02_ch_nmrexp import analysis_failure_policy as e02
from magnet_provider_bindings.g_01_nmr_forward import analysis_failure_policy as g01


class SourceDiagnosticTests(unittest.TestCase):
    def test_specific_evidence_survives_policy_without_copying_source(self):
        for admit, policy_module, parse in (
            (admit_provider_input, e01, e01.parse_e01_analysis_failure_policy),
            (admit_e02, e02, e02.parse_analysis_failure_policy),
            (admit_g01, g01, g01.parse_analysis_failure_policy),
        ):
            policy = parse(policy_module.POLICY_PATH.read_bytes())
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
                    publication = policy.resolve(ClassifiedAnalysisFailure(
                        "provider_input_rejected", ProviderDiagnosticText(message),
                    ))
                    self.assertEqual(publication.failure_code, "input_rejected")
                    self.assertEqual(publication.failure_message, message)
