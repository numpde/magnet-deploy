from __future__ import annotations

import unittest

from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressError,
    AttemptProgressPhase,
    InvalidProgressResponse,
    ProgressResponseDrift,
    parse_attempt_progress_response,
    prepare_attempt_progress,
)
from magnet_provider.canonical_json import canonical_json_bytes


EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64


class AttemptProgressContractTests(unittest.TestCase):
    def test_prepares_path_identity_and_exact_body(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.PREPARING,
        )

        self.assertEqual(command.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "phase": "preparing",
                    "schema_id": ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
                }
            ),
        )
        with self.assertRaises(AttemptProgressError):
            prepare_attempt_progress(
                execution_attempt_ref="execution_attempt:not-valid",
                phase=AttemptProgressPhase.PREPARING,
            )

    def test_parses_receipt_bound_to_the_command(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
        )

        receipt = parse_attempt_progress_response(
            _response(),
            command=command,
        )

        self.assertIsNone(receipt)

    def test_rejects_untrusted_shape_and_command_drift(self) -> None:
        command = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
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


def _response(**changes: object) -> bytes:
    values = {
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "phase": "running",
        "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
        "updated_at": "2026-07-18T09:30:00Z",
    }
    return canonical_json_bytes(values | changes)  # type: ignore[arg-type]
