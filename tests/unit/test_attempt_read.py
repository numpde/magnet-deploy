from __future__ import annotations

import unittest

from magnet_provider.attempt_read import (
    ATTEMPT_READ_RESPONSE_SCHEMA_ID,
    AttemptReadResponseDrift,
    InvalidAttemptReadResponse,
    parse_attempt_read_response,
)
from magnet_provider.canonical_json import canonical_json_bytes


ATTEMPT_REF = "execution_attempt:sha256:" + "1" * 64
JOB_REF = "job:one"


def _response(**changes: object) -> bytes:
    document = {
        "execution_attempt_ref": ATTEMPT_REF,
        "job_ref": JOB_REF,
        "job_state": "open",
        "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
        "state": "in_progress",
    }
    document.update(changes)
    return canonical_json_bytes(document)


class AttemptReadResponseTests(unittest.TestCase):
    def test_returns_only_bound_lifecycle_facts(self) -> None:
        for job_state in ("open", "closed", "cancelled"):
            with self.subTest(job_state=job_state):
                snapshot = parse_attempt_read_response(
                    _response(job_state=job_state),
                    expected_execution_attempt_ref=ATTEMPT_REF,
                    expected_job_ref=JOB_REF,
                )

                self.assertEqual(snapshot.execution_attempt_ref, ATTEMPT_REF)
                self.assertEqual(snapshot.job_ref, JOB_REF)
                self.assertEqual(snapshot.attempt_state, "in_progress")
                self.assertEqual(snapshot.job_state, job_state)

        for attempt_state in ("succeeded", "failed", "expired"):
            with self.subTest(attempt_state=attempt_state):
                snapshot = parse_attempt_read_response(
                    _response(state=attempt_state),
                    expected_execution_attempt_ref=ATTEMPT_REF,
                    expected_job_ref=JOB_REF,
                )
                self.assertEqual(snapshot.attempt_state, attempt_state)

    def test_rejects_untrusted_shape_and_vocabulary(self) -> None:
        cases = (
            (_response(extra="value"), "invalid_response_shape"),
            (_response(schema_id="other.v1"), "wrong_response_schema_id"),
            (_response(state="queued"), "invalid_attempt_state"),
            (_response(job_state="submitted"), "invalid_job_state"),
            (_response(job_state="running"), "invalid_job_state"),
            (_response(execution_attempt_ref="attempt:bad"), "invalid_execution_attempt_ref"),
            (_response(job_ref=""), "invalid_job_ref"),
            (b"{}", "invalid_response_shape"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(InvalidAttemptReadResponse) as caught:
                    parse_attempt_read_response(
                        raw,
                        expected_execution_attempt_ref=ATTEMPT_REF,
                        expected_job_ref=JOB_REF,
                    )
                self.assertEqual(caught.exception.reason, reason)

    def test_distinguishes_safe_identity_drift_from_invalid_data(self) -> None:
        cases = (
            (
                _response(execution_attempt_ref="execution_attempt:sha256:" + "2" * 64),
                "execution_attempt_ref_mismatch",
            ),
            (_response(job_ref="job:other"), "job_ref_mismatch"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(AttemptReadResponseDrift) as caught:
                    parse_attempt_read_response(
                        raw,
                        expected_execution_attempt_ref=ATTEMPT_REF,
                        expected_job_ref=JOB_REF,
                    )
                self.assertEqual(caught.exception.reason, reason)


if __name__ == "__main__":
    unittest.main()
