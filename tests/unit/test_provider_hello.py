from __future__ import annotations

from datetime import UTC, datetime
import unittest

from magnet_provider.canonical_json import (
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.provider_hello import (
    PROVIDER_HELLO_REQUEST_SCHEMA_ID,
    PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
    ProviderHelloAnalysisOffering,
    ProviderHelloError,
    parse_provider_hello_response,
    prepare_provider_hello,
)


class ProviderHelloTests(unittest.TestCase):
    def test_text_rejections_explain_constraints_without_echoing_contents(self) -> None:
        """Different presentation defects need different fixes, not one opaque code."""

        cases = (
            (None, ("string",)),
            ("", ("empty",)),
            ("private-description-" + "x" * 1317, ("1337", "1024", "characters")),
            ("private\0value", ("U+0000", "8", "counted from 1")),
            ("private\ud800value", ("U+D800", "8")),
        )
        for value, facts in cases:
            with self.subTest(facts=facts), self.assertRaises(ProviderHelloError) as raised:
                ProviderHelloAnalysisOffering("peaks_from_mol", value)
            self.assertEqual(raised.exception.reason, "invalid_analysis_description")
            for fact in facts:
                self.assertIn(fact, raised.exception.detail)
            self.assertNotIn("private", raised.exception.detail)

    def test_prepares_one_complete_ordered_snapshot(self) -> None:
        command = _command(
            ProviderHelloAnalysisOffering("second_kind", "Second analysis."),
        )

        self.assertEqual(command.provider_ref, "provider:nmr-core")
        self.assertEqual(
            parse_canonical_json_bytes(command.canonical_body),
            {
                "analysis_offerings": [
                    {
                        "analysis_kind_ref": "mol_from_1h_peaks",
                        "description": "Structure elucidation.",
                    },
                    {
                        "analysis_kind_ref": "second_kind",
                        "description": "Second analysis.",
                    },
                ],
                "description": "Provider description.",
                "display_name": "NMR provider",
                "schema_id": PROVIDER_HELLO_REQUEST_SCHEMA_ID,
            },
        )

    def test_rejects_invalid_local_presentation(self) -> None:
        with self.assertRaisesRegex(ProviderHelloError, "invalid_display_name"):
            prepare_provider_hello(
                provider_ref="provider:nmr-core",
                display_name="bad\0name",
                description="Provider description.",
                analysis_offerings=(),
            )
        duplicate = ProviderHelloAnalysisOffering(
            "mol_from_1h_peaks",
            "Duplicate.",
        )
        with self.assertRaisesRegex(ProviderHelloError, "duplicate_analysis_kind"):
            _command(duplicate)

    def test_binds_the_server_receipt_to_provider_identity(self) -> None:
        command = _command()
        accepted_at = "2026-07-29T15:30:00.000001Z"
        response = canonical_json_bytes(
            {
                "accepted_at": accepted_at,
                "provider_ref": command.provider_ref,
                "schema_id": PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
            }
        )
        self.assertEqual(
            parse_provider_hello_response(response, command=command),
            datetime(2026, 7, 29, 15, 30, 0, 1, tzinfo=UTC),
        )
        drifted = response.replace(b"provider:nmr-core", b"provider:other")
        with self.assertRaisesRegex(ProviderHelloError, "provider_ref_mismatch"):
            parse_provider_hello_response(drifted, command=command)


def _command(
    *additional: ProviderHelloAnalysisOffering,
):
    return prepare_provider_hello(
        provider_ref="provider:nmr-core",
        display_name="NMR provider",
        description="Provider description.",
        analysis_offerings=(
            ProviderHelloAnalysisOffering(
                "mol_from_1h_peaks",
                "Structure elucidation.",
            ),
            *additional,
        ),
    )


if __name__ == "__main__":
    unittest.main()
