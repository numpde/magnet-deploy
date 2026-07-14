from __future__ import annotations

from datetime import UTC, datetime
import unittest

from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    MAX_ANALYSIS_KIND_REF_BYTES,
    MAX_ATTEMPT_START_RESPONSE_BYTES,
    AttemptStartError,
    InvalidStartResponse,
    PreparedAttemptStart,
    StartResponseDrift,
    StartDisposition,
    ValidatedStartResponse,
    parse_attempt_start_response,
    prepare_attempt_start,
)
from magnet_provider.canonical_json import canonical_json_bytes


JOB_REF = "job:one"
PROVIDER_REF = "provider:one"
ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64


def _command() -> PreparedAttemptStart:
    return prepare_attempt_start(
        job_ref=JOB_REF,
        provider_ref=PROVIDER_REF,
        provider_attempt_key=ATTEMPT_KEY,
    )


def _response(**changes: object) -> bytes:
    value = {
        "analysis_kind_ref": "mol_from_1h_peaks",
        "execution_attempt_ref": EXECUTION_REF,
        "job_ref": JOB_REF,
        "provider_ref": PROVIDER_REF,
        "replayed": False,
        "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID,
        "started_at": "2026-07-13T12:34:56.123456Z",
        "state": "in_progress",
    }
    return canonical_json_bytes(value | changes)  # type: ignore[arg-type]


class PreparedAttemptStartTests(unittest.TestCase):
    def test_prepares_one_exact_canonical_body(self) -> None:
        command = _command()
        self.assertEqual(
            command.canonical_body,
            canonical_json_bytes(
                {
                    "job_ref": JOB_REF,
                    "provider_attempt_key": ATTEMPT_KEY,
                    "provider_ref": PROVIDER_REF,
                    "schema_id": ATTEMPT_START_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertEqual(command.canonical_body, _command().canonical_body)

    def test_rejects_invalid_fields_and_forged_body(self) -> None:
        cases = (
            ({"job_ref": "bad"}, "invalid_job_ref"),
            ({"provider_ref": "bad"}, "invalid_provider_ref"),
            ({"provider_attempt_key": "private value"}, "invalid_provider_attempt_key"),
        )
        values = {
            "job_ref": JOB_REF,
            "provider_ref": PROVIDER_REF,
            "provider_attempt_key": ATTEMPT_KEY,
        }
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(AttemptStartError) as caught:
                    prepare_attempt_start(**(values | change))
                self.assertEqual(caught.exception.reason, reason)

        with self.assertRaises(AttemptStartError) as caught:
            PreparedAttemptStart(
                **values,
                canonical_body=b"{}",
            )
        self.assertEqual(caught.exception.reason, "canonical_body_mismatch")

    def test_maximum_bounded_fields_fit_projected_body_ceiling(self) -> None:
        command = prepare_attempt_start(
            job_ref="j:" + "a" * 1_022,
            provider_ref="p:" + "a" * 1_022,
            provider_attempt_key="a" * 128,
        )
        self.assertEqual(len(command.canonical_body), 2_296)


class AttemptStartResponseTests(unittest.TestCase):
    def test_returns_each_closed_disposition(self) -> None:
        cases = (
            ("in_progress", False, StartDisposition.FRESH_IN_PROGRESS),
            ("in_progress", True, StartDisposition.REPLAYED_IN_PROGRESS),
            ("succeeded", True, StartDisposition.REPLAYED_SUCCEEDED),
            ("failed", True, StartDisposition.REPLAYED_FAILED),
        )
        for state, replayed, disposition in cases:
            with self.subTest(state=state, replayed=replayed):
                receipt = parse_attempt_start_response(
                    _response(state=state, replayed=replayed),
                    command=_command(),
                    expected_analysis_kind_ref="mol_from_1h_peaks",
                )
                self.assertEqual(receipt.disposition, disposition)
                self.assertEqual(receipt.provider_attempt_key, ATTEMPT_KEY)
                self.assertEqual(receipt.execution_attempt_ref, EXECUTION_REF)
                self.assertEqual(receipt.started_at.tzinfo, UTC)

    def test_terminal_without_replay_is_typed_drift(self) -> None:
        for state in ("succeeded", "failed"):
            with self.subTest(state=state):
                with self.assertRaises(StartResponseDrift) as caught:
                    parse_attempt_start_response(
                        _response(state=state),
                        command=_command(),
                        expected_analysis_kind_ref="mol_from_1h_peaks",
                    )
                self.assertEqual(caught.exception.reason, "fresh_terminal_state")
                self.assertEqual(caught.exception.response.state, state)

    def test_identity_drift_retains_only_structurally_valid_response(self) -> None:
        cases = (
            ({"job_ref": "job:other"}, "job_ref_mismatch"),
            ({"provider_ref": "provider:other"}, "provider_ref_mismatch"),
            ({"analysis_kind_ref": "other"}, "analysis_kind_ref_mismatch"),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(StartResponseDrift) as caught:
                    parse_attempt_start_response(
                        _response(**change),
                        command=_command(),
                        expected_analysis_kind_ref="mol_from_1h_peaks",
                    )
                self.assertEqual(caught.exception.reason, reason)
                self.assertIs(type(caught.exception.response), ValidatedStartResponse)

    def test_rejects_malformed_response_without_typed_evidence(self) -> None:
        cases = (
            (None, "response_type"),
            (b'{"schema_id": "x"}', "invalid_response_json"),
            (canonical_json_bytes({"schema_id": "x"}), "invalid_response_shape"),
            (_response(schema_id="other.v1"), "wrong_response_schema_id"),
            (_response(execution_attempt_ref="bad"), "invalid_execution_attempt_ref"),
            (_response(job_ref="bad"), "invalid_job_ref"),
            (_response(provider_ref="bad"), "invalid_provider_ref"),
            (_response(analysis_kind_ref=""), "invalid_analysis_kind_ref"),
            (_response(state="queued"), "invalid_state"),
            (_response(replayed=1), "replayed_type"),
            (_response(started_at="2026-02-30T00:00:00Z"), "invalid_started_at"),
        )
        for value, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(InvalidStartResponse) as caught:
                    parse_attempt_start_response(
                        value,  # type: ignore[arg-type]
                        command=_command(),
                        expected_analysis_kind_ref="mol_from_1h_peaks",
                    )
                self.assertNotIsInstance(caught.exception, StartResponseDrift)
                self.assertEqual(caught.exception.reason, reason)
                self.assertIsNone(caught.exception.__cause__)

    def test_response_bound_is_exact_for_worst_case_escaping(self) -> None:
        maximum_command = prepare_attempt_start(
            job_ref="j:" + "a" * 1_022,
            provider_ref="p:" + "a" * 1_022,
            provider_attempt_key=ATTEMPT_KEY,
        )
        maximum_analysis_kind = '"' * MAX_ANALYSIS_KIND_REF_BYTES
        maximum = _response(
            analysis_kind_ref=maximum_analysis_kind,
            job_ref=maximum_command.job_ref,
            provider_ref=maximum_command.provider_ref,
            started_at="9999-12-31T23:59:59.999999Z",
        )
        self.assertEqual(len(maximum), MAX_ATTEMPT_START_RESPONSE_BYTES)
        receipt = parse_attempt_start_response(
            maximum,
            command=maximum_command,
            expected_analysis_kind_ref=maximum_analysis_kind,
        )
        self.assertEqual(receipt.disposition, StartDisposition.FRESH_IN_PROGRESS)
        with self.assertRaises(AttemptStartError) as caught:
            parse_attempt_start_response(
                maximum + b"x",
                command=_command(),
                expected_analysis_kind_ref="mol_from_1h_peaks",
            )
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_errors_do_not_echo_private_values(self) -> None:
        with self.assertRaises(AttemptStartError) as caught:
            parse_attempt_start_response(
                _response(job_ref="job:private_secret"),
                command=_command(),
                expected_analysis_kind_ref="mol_from_1h_peaks",
            )
        self.assertNotIn("private", str(caught.exception))

    def test_rejects_forged_command_before_response_parsing(self) -> None:
        command = _command()
        object.__setattr__(command, "canonical_body", b"{}")
        with self.assertRaises(AttemptStartError) as caught:
            parse_attempt_start_response(
                _response(),
                command=command,
                expected_analysis_kind_ref="mol_from_1h_peaks",
            )
        self.assertNotIsInstance(caught.exception, InvalidStartResponse)
        self.assertEqual(caught.exception.reason, "canonical_body_mismatch")

        with self.assertRaises(AttemptStartError) as caught:
            parse_attempt_start_response(
                _response(),
                command=_command(),
                expected_analysis_kind_ref="",
            )
        self.assertNotIsInstance(caught.exception, InvalidStartResponse)
        self.assertEqual(caught.exception.reason, "invalid_analysis_kind_ref")

    def test_started_at_is_evidence_not_a_local_freshness_check(self) -> None:
        receipt = parse_attempt_start_response(
            _response(started_at="2000-01-01T00:00:00Z"),
            command=_command(),
            expected_analysis_kind_ref="mol_from_1h_peaks",
        )
        self.assertEqual(receipt.started_at, datetime(2000, 1, 1, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
