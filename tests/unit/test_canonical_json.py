from __future__ import annotations

from decimal import Decimal
import unittest

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


class CanonicalJsonBytesTests(unittest.TestCase):
    def test_emits_exact_compact_sorted_utf8_bytes(self) -> None:
        value = {"z": [3, {"b": False, "a": None}], "a": "é"}

        rendered = canonical_json_bytes(value)

        self.assertEqual(
            rendered,
            b'{"a":"\xc3\xa9","z":[3,{"a":null,"b":false}]}',
        )

    def test_preserves_array_order_and_json_escaping(self) -> None:
        self.assertEqual(
            canonical_json_bytes(["quote\"", "slash/", "back\\", "line\n\t\u0001"]),
            b'["quote\\\"","slash/","back\\\\","line\\n\\t\\u0001"]',
        )

    def test_preserves_unicode_without_normalization_or_ascii_escaping(self) -> None:
        composed = canonical_json_bytes({"value": "é😀"})
        decomposed = canonical_json_bytes({"value": "e\u0301😀"})

        self.assertEqual(composed, '{"value":"é😀"}'.encode())
        self.assertEqual(decomposed, '{"value":"e\u0301😀"}'.encode())
        self.assertNotEqual(composed, decomposed)

    def test_accepts_integer_boolean_null_and_empty_containers(self) -> None:
        self.assertEqual(
            canonical_json_bytes([None, True, False, 0, -1, 2**80, [], {}]),
            b'[null,true,false,0,-1,1208925819614629174706176,[],{}]',
        )

    def test_does_not_mutate_input_containers(self) -> None:
        value = {"z": [2, 1], "a": {"b": True}}
        original = {"z": [2, 1], "a": {"b": True}}

        canonical_json_bytes(value)

        self.assertEqual(value, original)

    def test_rejects_unsupported_values_with_nested_path(self) -> None:
        unsupported = (
            1.0,
            float("nan"),
            float("inf"),
            Decimal("1"),
            b"bytes",
            (1,),
            {1},
        )
        for value in unsupported:
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaisesRegex(
                    CanonicalJsonTypeError,
                    r"\$\[<member:0>\]\[0\]",
                ) as caught:
                    canonical_json_bytes({"patient-secret": [value]})
                self.assertNotIn("patient-secret", str(caught.exception))

    def test_rejects_non_string_object_key(self) -> None:
        with self.assertRaisesRegex(CanonicalJsonTypeError, "object key"):
            canonical_json_bytes({1: "value"})  # type: ignore[dict-item]

    def test_rejects_container_subclasses(self) -> None:
        class CustomList(list[object]):
            pass

        with self.assertRaises(CanonicalJsonTypeError):
            canonical_json_bytes(CustomList())  # type: ignore[arg-type]

    def test_rejects_lone_surrogates_without_echoing_input(self) -> None:
        sensitive = "secret\ud800value"

        with self.assertRaises(CanonicalJsonValueError) as caught:
            canonical_json_bytes({"text": sensitive})

        self.assertNotIn("secret", str(caught.exception))

    def test_rejects_direct_and_indirect_cycles(self) -> None:
        direct: list[object] = []
        direct.append(direct)
        indirect: list[object] = []
        wrapper = {"nested": indirect}
        indirect.append(wrapper)

        for value in (direct, wrapper):
            with self.subTest(kind="cycle"):
                with self.assertRaisesRegex(CanonicalJsonValueError, "cycle"):
                    canonical_json_bytes(value)  # type: ignore[arg-type]

    def test_translates_excessive_nesting_to_stable_value_error(self) -> None:
        value: list[object] = []
        for _ in range(2000):
            value = [value]

        with self.assertRaisesRegex(CanonicalJsonValueError, "recursion capacity"):
            canonical_json_bytes(value)  # type: ignore[arg-type]

    def test_does_not_echo_sensitive_key_when_cycle_is_rejected(self) -> None:
        value: dict[str, object] = {}
        value["patient-secret"] = value

        with self.assertRaises(CanonicalJsonValueError) as caught:
            canonical_json_bytes(value)  # type: ignore[arg-type]

        self.assertNotIn("patient-secret", str(caught.exception))


class ParseCanonicalJsonBytesTests(unittest.TestCase):
    def test_round_trips_exact_canonical_vectors(self) -> None:
        vectors = (
            b"null",
            b"true",
            b"-12",
            b'[{"a":"\xc3\xa9"},false]',
            b'{"a":1,"z":[null]}',
        )
        for vector in vectors:
            with self.subTest(vector=vector):
                parsed = parse_canonical_json_bytes(vector)
                self.assertEqual(canonical_json_bytes(parsed), vector)

    def test_rejects_wrong_input_carrier(self) -> None:
        for value in ("{}", bytearray(b"{}"), memoryview(b"{}")):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaisesRegex(CanonicalJsonDecodeError, "input_type"):
                    parse_canonical_json_bytes(value)  # type: ignore[arg-type]

    def test_rejects_ambiguous_or_non_json_tokens(self) -> None:
        cases = {
            b'{"a":1,"a":2}': "duplicate_key",
            b'{"nested":{"secret":1,"secret":2}}': "duplicate_key",
            b"1.0": "fractional_number",
            b"1e0": "fractional_number",
            b"NaN": "non_finite_number",
            b"Infinity": "non_finite_number",
            b"-Infinity": "non_finite_number",
            b"": "invalid_json",
            b"{": "invalid_json",
            b"{} trailing": "invalid_json",
            b"\xff": "invalid_utf8",
        }
        for value, reason in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(CanonicalJsonDecodeError, reason):
                    parse_canonical_json_bytes(value)

    def test_rejects_equivalent_but_noncanonical_spellings(self) -> None:
        values = (
            b" {}",
            b"{}\n",
            b'{"z":1,"a":2}',
            b'{"value":"\\u00e9"}',
            b'{"value":"\\/"}',
            b'{"value":"\\ud83d\\ude00"}',
            b"-0",
            b"\xef\xbb\xbf{}",
        )
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(CanonicalJsonDecodeError):
                    parse_canonical_json_bytes(value)

    def test_duplicate_error_does_not_echo_sensitive_key(self) -> None:
        value = b'{"patient-secret":1,"patient-secret":2}'

        with self.assertRaises(CanonicalJsonDecodeError) as caught:
            parse_canonical_json_bytes(value)

        self.assertEqual(caught.exception.reason, "duplicate_key")
        self.assertNotIn("patient-secret", str(caught.exception))

    def test_decoder_failures_do_not_chain_input_bearing_exceptions(self) -> None:
        for value in (b"\xffsecret", b'{"secret":'):
            with self.subTest(value=value):
                with self.assertRaises(CanonicalJsonDecodeError) as caught:
                    parse_canonical_json_bytes(value)
                self.assertIsNone(caught.exception.__cause__)
                self.assertIsNone(caught.exception.__context__)

    def test_normalizes_hostile_nesting_and_integer_capacity(self) -> None:
        cases = (
            (b"[" * 2000 + b"]" * 2000, "excessive_nesting"),
            (b"9" * 5000, "integer_capacity"),
        )
        for value, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(CanonicalJsonDecodeError) as caught:
                    parse_canonical_json_bytes(value)
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("999999", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
