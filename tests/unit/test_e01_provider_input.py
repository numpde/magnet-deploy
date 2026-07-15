from __future__ import annotations

import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.e01.provider_input import (
    MAX_CANONICAL_PROVIDER_INPUT_BYTES,
    MAX_PROVIDER_INPUT_TEXT_BYTES,
    ProviderFreeformInput,
    ProviderInputError,
    parse_provider_freeform_input,
)


def _input_bytes(text: str = "13 carbons\n1H NMR") -> bytes:
    return canonical_json_bytes(
        {
            "schema_id": "nmr.job.specification.v1",
            "specification": {
                "contract_ref": "magnet.e01.freeform.v1",
                "text": text,
            },
        }
    )


def _parse(value: bytes) -> ProviderFreeformInput:
    return parse_provider_freeform_input(value)


class ProviderInputTests(unittest.TestCase):
    def test_accepts_exact_freeform_contract(self) -> None:
        raw = _input_bytes("Café\n\t1H")
        parsed = _parse(raw)
        self.assertEqual(parsed.text, "Café\n\t1H")

    def test_rejects_wrong_carrier_and_bounds_before_parsing(self) -> None:
        with self.assertRaises(ProviderInputError) as caught:
            parse_provider_freeform_input(None)  # type: ignore[arg-type]
        self.assertEqual(caught.exception.reason, "input_type")

        oversized = b"x" * (MAX_CANONICAL_PROVIDER_INPUT_BYTES + 1)
        with self.assertRaises(ProviderInputError) as caught:
            parse_provider_freeform_input(oversized)
        self.assertEqual(caught.exception.reason, "input_too_large")

    def test_rejects_noncanonical_or_ambiguous_json(self) -> None:
        for raw in (
            b'{"schema_id":"nmr.job.specification.v1", "specification":{}}',
            b'{"schema_id":"nmr.job.specification.v1","schema_id":"nmr.job.specification.v1","specification":{}}',
        ):
            with self.subTest(raw=raw[:30]):
                with self.assertRaises(ProviderInputError) as caught:
                    _parse(raw)
                self.assertEqual(caught.exception.reason, "invalid_canonical_json")

    def test_rejects_unknown_or_wrong_envelope_fields(self) -> None:
        valid = {
            "schema_id": "nmr.job.specification.v1",
            "specification": {
                "contract_ref": "magnet.e01.freeform.v1",
                "text": "1H",
            },
        }
        cases = (
            ({**valid, "extra": 1}, "invalid_envelope_shape"),
            ({"schema_id": valid["schema_id"]}, "invalid_envelope_shape"),
            (
                {**valid, "schema_id": "nmr.job.specification.v2"},
                "unsupported_schema_id",
            ),
            (
                {**valid, "specification": {**valid["specification"], "extra": 1}},
                "invalid_specification_shape",
            ),
            ({**valid, "specification": []}, "invalid_specification_shape"),
            (
                {
                    **valid,
                    "specification": {"contract_ref": "magnet.e01.freeform.v1"},
                },
                "invalid_specification_shape",
            ),
            (
                {
                    **valid,
                    "specification": {
                        **valid["specification"],
                        "contract_ref": "other.v1",
                    },
                },
                "unsupported_contract_ref",
            ),
        )
        for value, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ProviderInputError) as caught:
                    _parse(canonical_json_bytes(value))
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_non_string_text_and_value_subclasses(self) -> None:
        class Text(str):
            pass

        value = {
            "schema_id": "nmr.job.specification.v1",
            "specification": {
                "contract_ref": "magnet.e01.freeform.v1",
                "text": 1,
            },
        }
        with self.assertRaises(ProviderInputError) as caught:
            _parse(canonical_json_bytes(value))
        self.assertEqual(caught.exception.reason, "invalid_text")

        with self.assertRaises(ProviderInputError) as caught:
            ProviderFreeformInput(text=Text("private"))
        self.assertEqual(caught.exception.reason, "invalid_text")
        self.assertNotIn("private", str(caught.exception))

    def test_rejects_empty_oversized_and_control_bearing_text(self) -> None:
        cases = (
            ("", "invalid_text"),
            ("a" * (MAX_PROVIDER_INPUT_TEXT_BYTES + 1), "text_too_large"),
            ("private\x00value", "text_contains_forbidden_character"),
            ("private\rvalue", "text_contains_forbidden_character"),
            ("private\N{ZERO WIDTH SPACE}value", "text_contains_forbidden_character"),
        )
        for text, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ProviderInputError) as caught:
                    _parse(_input_bytes(text))
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("private", str(caught.exception))

    def test_text_byte_limit_is_inclusive(self) -> None:
        self.assertEqual(
            len(_parse(_input_bytes("a" * MAX_PROVIDER_INPUT_TEXT_BYTES)).text),
            16_384,
        )

        escape_heavy = _input_bytes('"' * MAX_PROVIDER_INPUT_TEXT_BYTES)
        self.assertEqual(len(escape_heavy), MAX_CANONICAL_PROVIDER_INPUT_BYTES)
        self.assertEqual(len(_parse(escape_heavy).text), MAX_PROVIDER_INPUT_TEXT_BYTES)

        self.assertEqual(len(_parse(_input_bytes("é" * 8_192)).text), 8_192)
        with self.assertRaises(ProviderInputError) as caught:
            _parse(_input_bytes("é" * 8_193))
        self.assertEqual(caught.exception.reason, "text_too_large")

    def test_value_cannot_be_constructed_in_an_invalid_state(self) -> None:
        with self.assertRaises(ProviderInputError) as caught:
            ProviderFreeformInput(text="")
        self.assertEqual(caught.exception.reason, "invalid_text")

        with self.assertRaises(ProviderInputError) as caught:
            ProviderFreeformInput(text="private\ud800value")
        self.assertEqual(caught.exception.reason, "invalid_text")
        self.assertNotIn("private", str(caught.exception))
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)


if __name__ == "__main__":
    unittest.main()
