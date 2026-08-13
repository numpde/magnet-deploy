from __future__ import annotations

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
import unittest

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
    MAX_ATTEMPT_FAIL_RESPONSE_BYTES,
    MAX_CANONICAL_RESULT_BYTES,
    MAX_FAILURE_CODE_CHARS,
    MAX_FAILURE_MESSAGE_CHARS,
    MAX_RESULT_SCHEMA_ID_CHARS,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    AttemptOutcomeError,
    CompleteResponseDrift,
    FailResponseDrift,
    InvalidCompleteResponse,
    InvalidFailResponse,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    require_maximum_result_bytes,
    parse_attempt_complete_response,
    parse_attempt_fail_response,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_REF = "execution_attempt:sha256:" + "a" * 64
OTHER_EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64
RESULT_SCHEMA_ID = "provider.result.v1"
RESULT = b"opaque result bytes"
FAILURE_CODE = "model_output_invalid"
FAILURE_MESSAGE = "Model output did not satisfy the release contract."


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


def _fingerprint(value: bytes) -> str:
    return "sha256:" + sha256(value).hexdigest()


def _analysis_result_ref(
    *,
    execution_attempt_ref: str = EXECUTION_REF,
    result_schema_id: str = RESULT_SCHEMA_ID,
    result_fingerprint: str | None = None,
) -> str:
    if result_fingerprint is None:
        result_fingerprint = _fingerprint(RESULT)
    material = canonical_json_bytes(
        {
            "execution_attempt_ref": execution_attempt_ref,
            "result_fingerprint": result_fingerprint,
            "result_schema_id": result_schema_id,
        }
    )
    return "analysis_result:sha256:" + sha256(material).hexdigest()


def _complete_command(
    *,
    result_schema_id: str = RESULT_SCHEMA_ID,
) -> PreparedAttemptComplete:
    return prepare_attempt_complete(
        execution_attempt_ref=EXECUTION_REF,
        result_schema_id=result_schema_id,
        canonical_result=RESULT,
    )


def _complete_response(**changes: object) -> bytes:
    values = {
        "analysis_result_ref": _analysis_result_ref(),
        "committed_at": "2026-07-13T12:34:56.123456Z",
        "execution_attempt_ref": EXECUTION_REF,
        "replayed": False,
        "result_byte_length": len(RESULT),
        "result_fingerprint": _fingerprint(RESULT),
        "result_schema_id": RESULT_SCHEMA_ID,
        "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    }
    return canonical_json_bytes(values | changes)


def _fail_command(
    *,
    failure_code: str = FAILURE_CODE,
    failure_message: str = FAILURE_MESSAGE,
) -> PreparedAttemptFail:
    return prepare_attempt_fail(
        execution_attempt_ref=EXECUTION_REF,
        failure_code=failure_code,
        failure_message=failure_message,
    )


def _fail_response(**changes: object) -> bytes:
    values = {
        "committed_at": "2026-07-13T12:34:56.123456Z",
        "execution_attempt_ref": EXECUTION_REF,
        "failure_code": FAILURE_CODE,
        "failure_message": FAILURE_MESSAGE,
        "replayed": False,
        "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    }
    return canonical_json_bytes(values | changes)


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


class AttemptCompleteResponseTests(unittest.TestCase):
    def test_returns_fresh_and_replayed_receipts(self) -> None:
        for replayed in (False, True):
            with self.subTest(replayed=replayed):
                receipt = parse_attempt_complete_response(
                    _complete_response(replayed=replayed),
                    command=_complete_command(),
                )
                self.assertIs(type(receipt), AttemptCompleteReceipt)
                self.assertEqual(receipt.execution_attempt_ref, EXECUTION_REF)
                self.assertEqual(receipt.analysis_result_ref, _analysis_result_ref())
                self.assertEqual(
                    receipt.committed_at,
                    datetime(2026, 7, 13, 12, 34, 56, 123456, tzinfo=UTC),
                )
                self.assertIs(receipt.replayed, replayed)

    def test_rejects_malformed_response_without_typed_evidence(self) -> None:
        cases = (
            (None, "response_type"),
            (b'{"schema_id": "x"}', "invalid_response_json"),
            (canonical_json_bytes({"schema_id": "x"}), "invalid_response_shape"),
            (
                _complete_response(schema_id="other.v1"),
                "wrong_response_schema_id",
            ),
            (
                _complete_response(execution_attempt_ref="bad"),
                "invalid_execution_attempt_ref",
            ),
            (
                _complete_response(analysis_result_ref="bad"),
                "invalid_analysis_result_ref",
            ),
            (_complete_response(result_schema_id=""), "invalid_result_schema_id"),
            (
                _complete_response(result_fingerprint="bad"),
                "invalid_result_fingerprint",
            ),
            (
                _complete_response(result_byte_length=0),
                "invalid_result_byte_length",
            ),
            (
                _complete_response(committed_at="2026-02-30T00:00:00Z"),
                "invalid_committed_at",
            ),
            (
                _complete_response(committed_at="2026-01-01T00:00:00+00:00"),
                "invalid_committed_at",
            ),
            (
                _complete_response(committed_at="2026-01-01T00:00:00.1Z"),
                "invalid_committed_at",
            ),
            (_complete_response(replayed=1), "replayed_type"),
        )
        for response_bytes, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(InvalidCompleteResponse) as caught:
                    parse_attempt_complete_response(
                        response_bytes,
                        command=_complete_command(),
                    )
                self.assertNotIsInstance(caught.exception, CompleteResponseDrift)
                self.assertEqual(caught.exception.reason, reason)
                self.assertIsNone(caught.exception.__cause__)

    def test_rejects_boolean_result_length_below_response_ceiling(self) -> None:
        result = b"x" * 10_000
        fingerprint = _fingerprint(result)
        command = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id=RESULT_SCHEMA_ID,
            canonical_result=result,
        )
        response = _complete_response(
            analysis_result_ref=_analysis_result_ref(
                result_fingerprint=fingerprint,
            ),
            result_byte_length=True,
            result_fingerprint=fingerprint,
        )
        with self.assertRaises(InvalidCompleteResponse) as caught:
            parse_attempt_complete_response(response, command=command)
        self.assertEqual(caught.exception.reason, "invalid_result_byte_length")

    def test_identity_mismatch_is_bounded_typed_drift(self) -> None:
        other_fingerprint = "sha256:" + "c" * 64
        cases = (
            (
                {
                    "analysis_result_ref": "analysis_result:sha256:" + "c" * 64,
                },
                "incoherent_analysis_result_ref",
            ),
            (
                {
                    "execution_attempt_ref": OTHER_EXECUTION_REF,
                    "analysis_result_ref": _analysis_result_ref(
                        execution_attempt_ref=OTHER_EXECUTION_REF,
                    ),
                },
                "execution_attempt_ref_mismatch",
            ),
            (
                {
                    "result_schema_id": "provider.result.v2",
                    "analysis_result_ref": _analysis_result_ref(
                        result_schema_id="provider.result.v2",
                    ),
                },
                "result_schema_id_mismatch",
            ),
            (
                {
                    "result_fingerprint": other_fingerprint,
                    "analysis_result_ref": _analysis_result_ref(
                        result_fingerprint=other_fingerprint,
                    ),
                },
                "result_fingerprint_mismatch",
            ),
            ({"result_byte_length": len(RESULT) - 1}, "result_byte_length_mismatch"),
        )
        for changes, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(CompleteResponseDrift) as caught:
                    parse_attempt_complete_response(
                        _complete_response(**changes),
                        command=_complete_command(),
                    )
                self.assertEqual(caught.exception.reason, reason)
                if reason == "result_schema_id_mismatch":
                    self.assertNotIn("provider.result.v2", str(caught.exception))

    def test_provider_response_ceiling_retains_bounded_drift(self) -> None:
        command = _complete_command()
        schema_id = "x" * MAX_RESULT_SCHEMA_ID_CHARS
        response = _complete_response(
            analysis_result_ref=_analysis_result_ref(result_schema_id=schema_id),
            committed_at="9999-12-31T23:59:59.999999Z",
            result_byte_length=MAX_CANONICAL_RESULT_BYTES,
            result_schema_id=schema_id,
        )
        self.assertLess(len(response), MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES)
        with self.assertRaises(CompleteResponseDrift) as drift:
            parse_attempt_complete_response(response, command=command)
        self.assertEqual(drift.exception.reason, "result_schema_id_mismatch")
        with self.assertRaises(InvalidCompleteResponse) as caught:
            parse_attempt_complete_response(
                b"x" * (MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES + 1),
                command=command,
            )
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_committed_at_is_evidence_not_a_freshness_check(self) -> None:
        receipt = parse_attempt_complete_response(
            _complete_response(committed_at="2000-01-01T00:00:00Z"),
            command=_complete_command(),
        )
        self.assertEqual(receipt.committed_at, datetime(2000, 1, 1, tzinfo=UTC))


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


class AttemptFailResponseTests(unittest.TestCase):
    def test_returns_fresh_and_replayed_receipts_without_failure_text(self) -> None:
        for replayed in (False, True):
            with self.subTest(replayed=replayed):
                receipt = parse_attempt_fail_response(
                    _fail_response(replayed=replayed),
                    command=_fail_command(),
                )
                self.assertIs(type(receipt), AttemptFailReceipt)
                self.assertEqual(receipt.execution_attempt_ref, EXECUTION_REF)
                self.assertEqual(
                    receipt.committed_at,
                    datetime(2026, 7, 13, 12, 34, 56, 123456, tzinfo=UTC),
                )
                self.assertIs(receipt.replayed, replayed)
                self.assertFalse(hasattr(receipt, "failure_code"))
                self.assertFalse(hasattr(receipt, "failure_message"))

    def test_rejects_malformed_response_without_promoting_text(self) -> None:
        cases = (
            (None, "response_type"),
            (b'{"schema_id": "x"}', "invalid_response_json"),
            (canonical_json_bytes({"schema_id": "x"}), "invalid_response_shape"),
            (_fail_response(schema_id="other.v1"), "wrong_response_schema_id"),
            (
                _fail_response(execution_attempt_ref="bad"),
                "invalid_execution_attempt_ref",
            ),
            (_fail_response(failure_code=""), "invalid_failure_code"),
            (_fail_response(failure_code="Bad code"), "invalid_failure_code"),
            (
                _fail_response(failure_code="", committed_at="bad"),
                "invalid_failure_code",
            ),
            (
                _fail_response(failure_message="private\0message"),
                "invalid_failure_message",
            ),
            (
                _fail_response(committed_at="2026-02-30T00:00:00Z"),
                "invalid_committed_at",
            ),
            (_fail_response(replayed=1), "replayed_type"),
        )
        for response_bytes, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(InvalidFailResponse) as caught:
                    parse_attempt_fail_response(
                        response_bytes,
                        command=_fail_command(),
                    )
                self.assertNotIsInstance(caught.exception, FailResponseDrift)
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("private", str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_exact_pair_mismatch_is_reason_only_drift(self) -> None:
        cases = (
            (
                {"execution_attempt_ref": OTHER_EXECUTION_REF},
                "execution_attempt_ref_mismatch",
            ),
            ({"failure_code": "private_code"}, "failure_code_mismatch"),
            ({"failure_message": "private message"}, "failure_message_mismatch"),
        )
        for changes, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(FailResponseDrift) as caught:
                    parse_attempt_fail_response(
                        _fail_response(**changes),
                        command=_fail_command(),
                    )
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("private", str(caught.exception))
                self.assertNotIn("private", repr(caught.exception))
                self.assertFalse(hasattr(caught.exception, "response"))
                self.assertFalse(hasattr(caught.exception, "failure_code"))
                self.assertFalse(hasattr(caught.exception, "failure_message"))

    def test_response_ceiling_covers_every_maximum_accepted_command(self) -> None:
        failure_code = "x" * MAX_FAILURE_CODE_CHARS
        failure_message = "y" * MAX_FAILURE_MESSAGE_CHARS
        command = _fail_command(
            failure_code=failure_code,
            failure_message=failure_message,
        )
        self.assertEqual(len(command.failure_message), MAX_FAILURE_MESSAGE_CHARS)
        response = _fail_response(
            committed_at="9999-12-31T23:59:59.999999Z",
            failure_code=failure_code,
            failure_message=failure_message,
        )
        self.assertLessEqual(len(response), MAX_ATTEMPT_FAIL_RESPONSE_BYTES)
        receipt = parse_attempt_fail_response(response, command=command)
        self.assertFalse(receipt.replayed)

        # The provider ceiling is independent of the retained command's size;
        # a longer but bounded returned pair is drift, not malformed transport.
        with self.assertRaises(FailResponseDrift) as drift:
            parse_attempt_fail_response(response, command=_fail_command())
        self.assertEqual(drift.exception.reason, "failure_code_mismatch")
        self.assertFalse(hasattr(drift.exception, "response"))

        with self.assertRaises(InvalidFailResponse) as caught:
            parse_attempt_fail_response(
                b"x" * (MAX_ATTEMPT_FAIL_RESPONSE_BYTES + 1),
                command=command,
            )
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_committed_at_is_evidence_not_a_freshness_check(self) -> None:
        receipt = parse_attempt_fail_response(
            _fail_response(committed_at="2000-01-01T00:00:00Z"),
            command=_fail_command(),
        )
        self.assertEqual(receipt.committed_at, datetime(2000, 1, 1, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
