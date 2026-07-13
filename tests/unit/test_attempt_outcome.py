from __future__ import annotations

from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
import unittest

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    MAX_ATTEMPT_COMPLETE_BODY_BYTES,
    MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
    MAX_ATTEMPT_FAIL_BODY_BYTES,
    MAX_RESULT_SCHEMA_ID_BYTES,
    AttemptCompleteReceipt,
    AttemptOutcomeError,
    CompleteResponseDrift,
    InvalidCompleteResponse,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    ValidatedCompleteResponse,
    parse_attempt_complete_response,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_REF = "execution_attempt:sha256:" + "a" * 64
OTHER_EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64
RESULT_SCHEMA_ID = "provider.result.v1"
RESULT = b"opaque result bytes"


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
    return canonical_json_bytes(values | changes)  # type: ignore[arg-type]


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

    def test_result_schema_id_defensive_bound_is_inclusive(self) -> None:
        command = prepare_attempt_complete(
            execution_attempt_ref=EXECUTION_REF,
            result_schema_id="x" * MAX_RESULT_SCHEMA_ID_BYTES,
            canonical_result=b"result",
        )
        self.assertEqual(len(command.result_schema_id), MAX_RESULT_SCHEMA_ID_BYTES)
        with self.assertRaises(AttemptOutcomeError) as caught:
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="x" * (MAX_RESULT_SCHEMA_ID_BYTES + 1),
                canonical_result=b"result",
            )
        self.assertEqual(caught.exception.reason, "invalid_result_schema_id")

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
                        response_bytes,  # type: ignore[arg-type]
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
                self.assertIs(
                    type(caught.exception.response),
                    ValidatedCompleteResponse,
                )
                if reason == "result_schema_id_mismatch":
                    self.assertNotIn("provider.result.v2", str(caught.exception))

    def test_provider_response_ceiling_is_exact_and_retains_longer_drift(self) -> None:
        schema_id = '"' * MAX_RESULT_SCHEMA_ID_BYTES
        command = _complete_command()
        response = _complete_response(
            analysis_result_ref=_analysis_result_ref(result_schema_id=schema_id),
            committed_at="9999-12-31T23:59:59.999999Z",
            result_byte_length=MAX_ATTEMPT_COMPLETE_BODY_BYTES,
            result_schema_id=schema_id,
        )
        self.assertEqual(len(response), MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES)
        with self.assertRaises(CompleteResponseDrift) as drift:
            parse_attempt_complete_response(response, command=command)
        self.assertEqual(drift.exception.reason, "result_schema_id_mismatch")
        with self.assertRaises(InvalidCompleteResponse) as caught:
            parse_attempt_complete_response(response + b"x", command=command)
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_rejects_forged_command_before_response_parsing(self) -> None:
        command = _complete_command()
        object.__setattr__(command, "canonical_body", b"{}")
        with self.assertRaises(AttemptOutcomeError) as caught:
            parse_attempt_complete_response(b"private response", command=command)
        self.assertNotIsInstance(caught.exception, InvalidCompleteResponse)
        self.assertEqual(caught.exception.reason, "canonical_body_mismatch")
        self.assertNotIn("private", str(caught.exception))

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
