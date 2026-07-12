from __future__ import annotations

from decimal import Decimal
import unittest

from magnet_provider.canonical_json import (
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    canonical_json_bytes,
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


if __name__ == "__main__":
    unittest.main()
