from __future__ import annotations

from datetime import UTC, datetime
import unittest

from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressError,
    AttemptProgressPhase,
    InvalidProgressResponse,
    ProgressResponseDrift,
    is_attempt_progress_condition_code,
    parse_attempt_progress_response,
    prepare_attempt_progress,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64


class AttemptProgressContractTests(unittest.TestCase):
    def test_condition_code_predicate_enforces_exact_non_null_contract(self) -> None:
        class StringSubclass(str):
            pass

        for condition_code in ("a", "a0_b1_c2", "x" * 128):
            with self.subTest(condition_code=condition_code):
                self.assertTrue(
                    is_attempt_progress_condition_code(condition_code)
                )

        for condition_code in (
            None,
            "",
            "not-valid",
            "Uppercase",
            "two__segments",
            "trailing_",
            "x" * 129,
            1,
            StringSubclass("looks_valid"),
        ):
            with self.subTest(condition_code=condition_code):
                self.assertFalse(
                    is_attempt_progress_condition_code(condition_code)
                )

    def test_prepares_path_identity_and_exact_body(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.PREPARING,
            condition_code=None,
        )

        self.assertEqual(command.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertIsNone(command.condition_code)
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "condition_code": None,
                    "phase": "preparing",
                    "schema_id": ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
                }
            ),
        )
        with self.assertRaises(AttemptProgressError):
            prepare_attempt_progress(
                execution_attempt_ref="execution_attempt:not-valid",
                phase=AttemptProgressPhase.PREPARING,
                condition_code=None,
            )

    def test_prepares_non_null_condition_code(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.PREPARING,
            condition_code="interpreter_deadline_exceeded",
        )

        self.assertEqual(
            command.condition_code,
            "interpreter_deadline_exceeded",
        )
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "condition_code": "interpreter_deadline_exceeded",
                    "phase": "preparing",
                    "schema_id": ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
                }
            ),
        )

    def test_rejects_invalid_local_condition_codes(self) -> None:
        for condition_code in (
            "",
            "not-valid",
            "Uppercase",
            "x" * 129,
            1,
        ):
            with self.subTest(condition_code=condition_code):
                with self.assertRaises(AttemptProgressError) as caught:
                    prepare_attempt_progress(
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.PREPARING,
                        condition_code=condition_code,  # type: ignore[arg-type]
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "invalid_condition_code",
                )

    def test_parses_receipt_bound_to_the_command(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code="interpreter_deadline_exceeded",
        )

        receipt = parse_attempt_progress_response(
            _response(condition_code="interpreter_deadline_exceeded"),
            command=command,
        )

        self.assertEqual(
            receipt,
            datetime(2026, 7, 18, 9, 30, tzinfo=UTC),
        )

    def test_rejects_untrusted_shape_and_command_drift(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code=None,
        )
        with self.assertRaises(InvalidProgressResponse):
            parse_attempt_progress_response(b"{}", command=command)
        with self.assertRaises(InvalidProgressResponse) as caught:
            parse_attempt_progress_response(
                _response(updated_at="2026-07-18T09:30:00.000000Z"),
                command=command,
            )
        self.assertEqual(caught.exception.reason, "invalid_updated_at")
        with self.assertRaises(ProgressResponseDrift):
            parse_attempt_progress_response(
                _response(phase="preparing"),
                command=command,
            )

    def test_rejects_invalid_response_condition_code(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code=None,
        )

        with self.assertRaises(InvalidProgressResponse) as caught:
            parse_attempt_progress_response(
                _response(condition_code="not-valid"),
                command=command,
            )

        self.assertEqual(caught.exception.reason, "invalid_condition_code")

    def test_rejects_response_condition_code_drift(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code="interpreter_deadline_exceeded",
        )

        with self.assertRaises(ProgressResponseDrift) as caught:
            parse_attempt_progress_response(
                _response(condition_code="interpreter_endpoints_exhausted"),
                command=command,
            )

        self.assertEqual(caught.exception.reason, "condition_code_mismatch")


def _response(**changes: object) -> bytes:
    values = {
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "condition_code": None,
        "phase": "running",
        "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
        "updated_at": "2026-07-18T09:30:00Z",
    }
    return canonical_json_bytes(values | changes)  # type: ignore[arg-type]
