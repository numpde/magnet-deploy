from __future__ import annotations

from base64 import b64encode
import unittest

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    MAX_CANONICAL_RESULT_BYTES,
    MAX_FAILURE_CODE_CHARS,
    MAX_FAILURE_MESSAGE_CHARS,
    MAX_RESULT_SCHEMA_ID_CHARS,
    AttemptOutcomeError,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    require_maximum_result_bytes,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_REF = "execution_attempt:sha256:" + "a" * 64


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


class PreparedAttemptCompleteTests(unittest.TestCase):
    def test_prepares_exact_body_without_parsing_opaque_result(self) -> None:
        result = b"not JSON\x00and still opaque"
        command = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id="provider.result.v1",
            canonical_result=result,
        )
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "canonical_result_base64": b64encode(result).decode("ascii"),
                    "execution_attempt_ref": EXECUTION_REF,
                    "result_schema_id": "provider.result.v1",
                    "schema_id": ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertEqual(
            command.canonical_body,
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="provider.result.v1",
                canonical_result=result,
            ).canonical_body,
        )

    def test_enforces_result_field_ceiling(self) -> None:
        largest = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id="x",
            canonical_result=b"x" * MAX_CANONICAL_RESULT_BYTES,
        )
        self.assertEqual(len(largest.canonical_result), MAX_CANONICAL_RESULT_BYTES)
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="x",
                canonical_result=b"x" * (MAX_CANONICAL_RESULT_BYTES + 1),
            )
        self.assertEqual(caught.exception.reason, "canonical_result_too_large")

    def test_result_schema_id_character_bound_is_inclusive(self) -> None:
        command = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id="é" * MAX_RESULT_SCHEMA_ID_CHARS,
            canonical_result=b"result",
        )
        self.assertEqual(len(command.result_schema_id), MAX_RESULT_SCHEMA_ID_CHARS)
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="x" * (MAX_RESULT_SCHEMA_ID_CHARS + 1),
                canonical_result=b"result",
            )
        self.assertEqual(caught.exception.reason, "invalid_result_schema_id")

    def test_result_schema_id_is_preserved_as_opaque_text(self) -> None:
        schema_id = " \tprovider.result.v1\n "
        command = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id=schema_id,
            canonical_result=b"result",
        )
        self.assertEqual(command.result_schema_id, schema_id)
        self.assertIn(
            b'"result_schema_id":" \\tprovider.result.v1\\n "',
            command.canonical_body,
        )

    def test_rejects_invalid_fields_and_body(self) -> None:
        cases = (
            ({"execution_attempt_ref": "bad"}, "invalid_execution_attempt_ref"),
            ({"result_schema_id": "hidden\0value"}, "invalid_result_schema_id"),
            ({"canonical_result": b""}, "invalid_canonical_result"),
            ({"canonical_result": bytearray(b"x")}, "invalid_canonical_result"),
        )
        values = {
            "execution_attempt_ref": EXECUTION_REF,
            "result_schema_id": "provider.result.v1",
            "canonical_result": b"result",
        }
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(AttemptOutcomeError) as caught:
                    prepare_attempt_complete(**(values | change))
                self.assertEqual(caught.exception.reason, reason)

        with self.assertRaises(AttemptOutcomeError) as caught:
            PreparedAttemptComplete(**values, canonical_body=b"{}")
        self.assertEqual(caught.exception.reason, "canonical_body_mismatch")


class PreparedAttemptFailTests(unittest.TestCase):
    def test_prepares_one_exact_canonical_body(self) -> None:
        command = prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_REF,
            failure_code="model_output_invalid",
            failure_message="Model output did not satisfy the release contract.",
        )
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "execution_attempt_ref": EXECUTION_REF,
                    "failure_code": "model_output_invalid",
                    "failure_message": (
                        "Model output did not satisfy the release contract."
                    ),
                    "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
                }
            ),
        )

    def test_field_bounds_are_inclusive(self) -> None:
        maximum = prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_REF,
            failure_code="x" * MAX_FAILURE_CODE_CHARS,
            failure_message="é" * MAX_FAILURE_MESSAGE_CHARS,
        )
        self.assertEqual(len(maximum.failure_message), MAX_FAILURE_MESSAGE_CHARS)
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="x",
                failure_message="y" * (MAX_FAILURE_MESSAGE_CHARS + 1),
            )
        self.assertEqual(caught.exception.reason, "invalid_failure_message")

    def test_failure_message_preserves_upstream_diagnostic_text(self) -> None:
        message = " first line\nsecond line\t"
        command = prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_REF,
            failure_code="model_output_invalid",
            failure_message=message,
        )
        self.assertEqual(command.failure_message, message)

    def test_rejects_invalid_fields_and_body(self) -> None:
        cases = (
            ({"execution_attempt_ref": "bad"}, "invalid_execution_attempt_ref"),
            ({"failure_code": ""}, "invalid_failure_code"),
            ({"failure_code": "Bad code"}, "invalid_failure_code"),
            ({"failure_message": "nul\0byte"}, "invalid_failure_message"),
        )
        values = {
            "execution_attempt_ref": EXECUTION_REF,
            "failure_code": "model_output_invalid",
            "failure_message": "Safe fixed message.",
        }
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(AttemptOutcomeError) as caught:
                    prepare_attempt_fail(**(values | change))
                self.assertEqual(caught.exception.reason, reason)

        with self.assertRaises(AttemptOutcomeError) as caught:
            PreparedAttemptFail(**values, canonical_body=b"{}")
        self.assertEqual(caught.exception.reason, "canonical_body_mismatch")

    def test_errors_do_not_echo_terminal_values(self) -> None:
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="private\nvalue",
                failure_message="safe",
            )
        self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
