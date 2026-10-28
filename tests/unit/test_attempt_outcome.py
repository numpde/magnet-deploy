"""Prove Magnet's producer-field bounds independently of SDK wire encoding."""

import unittest

from magnet_provider.attempt_outcome import (
    MAX_CANONICAL_RESULT_BYTES, MAX_FAILURE_CODE_CHARS, MAX_FAILURE_MESSAGE_CHARS,
    MAX_RESULT_SCHEMA_ID_CHARS, AttemptOutcomeError,
    require_maximum_result_bytes, require_failure_code, require_failure_message,
    require_result_schema_id,
)


class MaximumResultBytesTests(unittest.TestCase):
    def test_returns_exact_integer_within_transport_bounds(self) -> None:
        for value in (1, MAX_CANONICAL_RESULT_BYTES):
            with self.subTest(value=value):
                self.assertIs(require_maximum_result_bytes(value), value)

    def test_rejects_wrong_type_and_out_of_bounds_values(self) -> None:
        for value in (True, 1.0, 0, -1, MAX_CANONICAL_RESULT_BYTES + 1):
            with self.subTest(value=value), self.assertRaisesRegex(
                AttemptOutcomeError, "invalid_maximum_result_bytes"
            ):
                require_maximum_result_bytes(value)


class ProducerOutcomeFieldTests(unittest.TestCase):
    def test_failure_code_bounds_and_grammar(self):
        maximum = "x" * MAX_FAILURE_CODE_CHARS
        self.assertEqual(require_failure_code(maximum), maximum)
        for value in (None, "", "a__b", "UPPER", "x" * (MAX_FAILURE_CODE_CHARS + 1)):
            with self.subTest(value=value), self.assertRaises(AttemptOutcomeError) as caught:
                require_failure_code(value)
            self.assertEqual(caught.exception.reason, "invalid_failure_code")

    def test_failure_message_preserves_text_within_the_scalar_bound(self):
        for value in (" leading\ntrailing ", "é" * MAX_FAILURE_MESSAGE_CHARS):
            self.assertEqual(require_failure_message(value), value)
        for value in (None, "", "private\0input", "\ud800", "x" * (MAX_FAILURE_MESSAGE_CHARS + 1)):
            with self.subTest(value=value), self.assertRaises(AttemptOutcomeError) as caught:
                require_failure_message(value)
            self.assertEqual(caught.exception.reason, "invalid_failure_message")
            self.assertNotIn("private", str(caught.exception))

    def test_result_schema_identity_is_opaque_bounded_scalar_text(self):
        for value in (" opaque schema ", "é" * MAX_RESULT_SCHEMA_ID_CHARS):
            self.assertEqual(require_result_schema_id(value), value)
        for value in (None, "", "private\0input", "\ud800", "x" * (MAX_RESULT_SCHEMA_ID_CHARS + 1)):
            with self.subTest(value=value), self.assertRaises(AttemptOutcomeError) as caught:
                require_result_schema_id(value)
            self.assertEqual(caught.exception.reason, "invalid_result_schema_id")
            self.assertNotIn("private", str(caught.exception))
