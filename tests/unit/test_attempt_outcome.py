from __future__ import annotations

from base64 import b64encode
import unittest

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    MAX_ATTEMPT_COMPLETE_BODY_BYTES,
    MAX_ATTEMPT_FAIL_BODY_BYTES,
    AttemptOutcomeError,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_REF = "execution_attempt:sha256:" + "a" * 64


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

    def test_enforces_exact_whole_body_ceiling(self) -> None:
        largest = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id="x",
            canonical_result=b"x" * 786_249,
        )
        self.assertEqual(len(largest.canonical_body), 1_048_574)
        self.assertLessEqual(
            len(largest.canonical_body),
            MAX_ATTEMPT_COMPLETE_BODY_BYTES,
        )
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="x",
                canonical_result=b"x" * 786_250,
            )
        self.assertEqual(caught.exception.reason, "complete_body_too_large")

    def test_rejects_invalid_fields_and_forged_body(self) -> None:
        cases = (
            ({"execution_attempt_ref": "bad"}, "invalid_execution_attempt_ref"),
            ({"result_schema_id": " hidden "}, "invalid_result_schema_id"),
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

    def test_body_ceiling_is_inclusive(self) -> None:
        maximum = prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_REF,
            failure_code="x",
            failure_message="y" * 3_870,
        )
        self.assertEqual(len(maximum.canonical_body), MAX_ATTEMPT_FAIL_BODY_BYTES)
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="x",
                failure_message="y" * 3_871,
            )
        self.assertEqual(caught.exception.reason, "fail_body_too_large")

    def test_rejects_invalid_fields_and_forged_body(self) -> None:
        cases = (
            ({"execution_attempt_ref": "bad"}, "invalid_execution_attempt_ref"),
            ({"failure_code": ""}, "invalid_failure_code"),
            ({"failure_message": "line\nbreak"}, "invalid_failure_message"),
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
