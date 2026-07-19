from __future__ import annotations

from base64 import b64encode
from hashlib import sha256
import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.job_input import (
    AdmittedFeedInputFacts,
    MAX_JOB_SPECIFICATION_BYTES,
    MAX_JOB_INPUT_READ_RESPONSE_BYTES,
    JobInputError,
    VerifiedJobInput,
    parse_job_input_read_response,
)


def _facts(exact_bytes: bytes, *, job_ref: str = "job:private_001") -> AdmittedFeedInputFacts:
    return AdmittedFeedInputFacts(
        job_ref=job_ref,
        input_schema_id="nmr.job.specification.text.v1",
        input_fingerprint="sha256:" + sha256(exact_bytes).hexdigest(),
        input_byte_length=len(exact_bytes),
    )


def _response(feed: AdmittedFeedInputFacts, exact_bytes: bytes, **changes: object) -> bytes:
    value = {
        "canonical_input_base64": b64encode(exact_bytes).decode("ascii"),
        "input_byte_length": feed.input_byte_length,
        "input_fingerprint": feed.input_fingerprint,
        "input_schema_id": feed.input_schema_id,
        "job_ref": feed.job_ref,
        "schema_id": "nmr.provider.job_input.read.response.v1",
    }
    return canonical_json_bytes(value | changes)  # type: ignore[arg-type]


class JobInputReadResponseTests(unittest.TestCase):
    def test_binds_feed_response_and_preserves_exact_text(self) -> None:
        exact_text = "  Café\n\t1H NMR  "
        exact_bytes = exact_text.encode("utf-8")
        feed = _facts(exact_bytes)

        verified = parse_job_input_read_response(
            _response(feed, exact_bytes),
            feed=feed,
        )

        self.assertEqual(
            verified,
            VerifiedJobInput(
                job_ref=feed.job_ref,
                input_fingerprint=feed.input_fingerprint,
                input_byte_length=feed.input_byte_length,
                specification_text=exact_text,
            ),
        )

    def test_does_not_apply_e01_policy_before_attempt_start(self) -> None:
        exact_bytes = b"future capability text\r"
        feed = _facts(exact_bytes)
        verified = parse_job_input_read_response(
            _response(feed, exact_bytes),
            feed=feed,
        )
        self.assertEqual(verified.specification_text, "future capability text\r")

    def test_rejects_feed_response_identity_disagreement(self) -> None:
        exact_bytes = b"13 carbons"
        feed = _facts(exact_bytes)
        cases = (
            ({"job_ref": "job:other"}, "job_ref_mismatch"),
            ({"input_schema_id": "nmr.job.other.v1"}, "invalid_input_schema_id"),
            ({"input_fingerprint": "sha256:" + "0" * 64}, "input_fingerprint_mismatch"),
            ({"input_byte_length": len(exact_bytes) - 1}, "input_byte_length_mismatch"),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobInputError) as caught:
                    parse_job_input_read_response(
                        _response(feed, exact_bytes, **change),
                        feed=feed,
                    )
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_decoded_bytes_that_disagree_with_feed(self) -> None:
        exact_bytes = b"13 carbons"
        feed = _facts(exact_bytes)
        cases = (
            (
                b64encode(exact_bytes + b" ").decode("ascii"),
                "decoded_input_byte_length_mismatch",
            ),
            (
                b64encode(b"x" * len(exact_bytes)).decode("ascii"),
                "decoded_input_fingerprint_mismatch",
            ),
        )
        for encoded, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobInputError) as caught:
                    parse_job_input_read_response(
                        _response(
                            feed,
                            exact_bytes,
                            canonical_input_base64=encoded,
                        ),
                        feed=feed,
                    )
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_invalid_response_and_text_encoding(self) -> None:
        exact_bytes = b"13 carbons"
        feed = _facts(exact_bytes)
        cases = (
            (b'{"schema_id": "x"}', "invalid_response_json"),
            (canonical_json_bytes({"schema_id": "x"}), "invalid_response_shape"),
            (
                _response(feed, exact_bytes, schema_id="nmr.provider.other.v1"),
                "wrong_response_schema_id",
            ),
            (
                _response(feed, exact_bytes, canonical_input_base64="a b"),
                "invalid_canonical_input_base64",
            ),
        )
        for response, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobInputError) as caught:
                    parse_job_input_read_response(response, feed=feed)
                self.assertEqual(caught.exception.reason, reason)

        invalid_utf8 = b"\xff"
        invalid_feed = _facts(invalid_utf8)
        with self.assertRaises(JobInputError) as caught:
            parse_job_input_read_response(
                _response(invalid_feed, invalid_utf8),
                feed=invalid_feed,
            )
        self.assertEqual(caught.exception.reason, "decoded_input_not_utf8")

        with self.assertRaises(JobInputError) as caught:
            parse_job_input_read_response(
                _response(feed, exact_bytes, canonical_input_base64="AB=="),
                feed=feed,
            )
        self.assertEqual(caught.exception.reason, "noncanonical_input_base64")

    def test_published_response_bound_contains_maximum_input(self) -> None:
        exact_bytes = b"a" * MAX_JOB_SPECIFICATION_BYTES
        feed = _facts(exact_bytes, job_ref="job:" + "a" * 124)
        response = _response(feed, exact_bytes)
        self.assertLess(len(response), MAX_JOB_INPUT_READ_RESPONSE_BYTES)
        self.assertEqual(
            parse_job_input_read_response(response, feed=feed).specification_text,
            exact_bytes.decode("ascii"),
        )

        with self.assertRaises(JobInputError) as caught:
            parse_job_input_read_response(
                b"x" * (MAX_JOB_INPUT_READ_RESPONSE_BYTES + 1),
                feed=feed,
            )
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_verified_value_rejects_unmeasured_construction(self) -> None:
        exact_bytes = b"13 carbons"
        feed = _facts(exact_bytes)
        with self.assertRaises(JobInputError) as caught:
            VerifiedJobInput(
                job_ref=feed.job_ref,
                input_fingerprint=feed.input_fingerprint,
                input_byte_length=feed.input_byte_length,
                specification_text="13 carbons ",
            )
        self.assertEqual(
            caught.exception.reason,
            "specification_text_byte_length_mismatch",
        )

    def test_errors_do_not_echo_private_upstream_values(self) -> None:
        exact_bytes = b"private text"
        feed = _facts(exact_bytes)
        with self.assertRaises(JobInputError) as caught:
            parse_job_input_read_response(
                _response(feed, exact_bytes, job_ref="job:private_secret"),
                feed=feed,
            )
        self.assertNotIn("private", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


if __name__ == "__main__":
    unittest.main()
