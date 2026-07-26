from __future__ import annotations

import unittest

from magnet_provider_bindings.e_01_jvae_nmrexp.provider_input import (
    MAX_PROVIDER_INPUT_TEXT_BYTES,
    ProviderInputError,
    admit_provider_input,
)


class ProviderInputTests(unittest.TestCase):
    def test_admits_exact_text_without_normalizing_it(self) -> None:
        text = "  Café\n\t1H  "
        self.assertEqual(admit_provider_input(text), text)

    def test_rejects_empty_oversized_and_control_bearing_text(self) -> None:
        cases = (
            (None, "invalid_text"),
            ("", "invalid_text"),
            ("a" * (MAX_PROVIDER_INPUT_TEXT_BYTES + 1), "text_too_large"),
            ("private\x00value", "text_contains_forbidden_character"),
            ("private\rvalue", "text_contains_forbidden_character"),
            ("private\N{ZERO WIDTH SPACE}value", "text_contains_forbidden_character"),
        )
        for text, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ProviderInputError) as caught:
                    admit_provider_input(text)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("private", str(caught.exception))

    def test_text_byte_limit_is_inclusive(self) -> None:
        text = "é" * (MAX_PROVIDER_INPUT_TEXT_BYTES // 2)
        self.assertIs(admit_provider_input(text), text)
        with self.assertRaises(ProviderInputError) as caught:
            admit_provider_input(text + "é")
        self.assertEqual(caught.exception.reason, "text_too_large")


if __name__ == "__main__":
    unittest.main()
