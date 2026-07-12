from __future__ import annotations

from base64 import b64encode
from hashlib import sha256
import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.contracts import parse_provider_freeform_input
from magnet_provider.upstream_protocol import (
    AdmittedFeedInputFacts,
    MAX_JOB_INPUT_READ_RESPONSE_BYTES,
    MAX_UPSTREAM_CANONICAL_INPUT_BYTES,
    UpstreamProtocolError,
    VerifiedCanonicalJobInput,
    parse_job_input_read_response,
)


def _canonical_input(*, contract_ref: str = "magnet.e01.freeform.v1") -> bytes:
    return canonical_json_bytes(
        {
            "schema_id": "nmr.job.specification.v1",
            "specification": {"contract_ref": contract_ref, "text": "13 carbons"},
        }
    )


def _facts(raw_input: bytes, *, job_ref: str = "job:private_001") -> AdmittedFeedInputFacts:
    return AdmittedFeedInputFacts(
        job_ref=job_ref,
        input_schema_id="nmr.job.specification.v1",
        input_fingerprint="sha256:" + sha256(raw_input).hexdigest(),
        input_byte_length=len(raw_input),
    )


def _response(feed: AdmittedFeedInputFacts, raw_input: bytes, **changes: object) -> bytes:
    value = {
        "canonical_input_base64": b64encode(raw_input).decode("ascii"),
        "input_byte_length": feed.input_byte_length,
        "input_fingerprint": feed.input_fingerprint,
        "input_schema_id": feed.input_schema_id,
        "job_ref": feed.job_ref,
        "schema_id": "nmr.provider.job_input.read.response.v1",
    }
    return canonical_json_bytes(value | changes)  # type: ignore[arg-type]


class JobInputReadResponseTests(unittest.TestCase):
    def test_binds_feed_response_and_decoded_bytes(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        verified = parse_job_input_read_response(_response(feed, raw_input), feed=feed)
        self.assertEqual(
            verified,
            VerifiedCanonicalJobInput(
                job_ref=feed.job_ref,
                input_fingerprint=feed.input_fingerprint,
                input_byte_length=feed.input_byte_length,
                canonical_input=raw_input,
            ),
        )
        self.assertEqual(parse_provider_freeform_input(verified.canonical_input).text, "13 carbons")

    def test_does_not_apply_provider_contract_before_attempt_start(self) -> None:
        raw_input = _canonical_input(contract_ref="future.contract.v1")
        feed = _facts(raw_input)
        verified = parse_job_input_read_response(_response(feed, raw_input), feed=feed)
        with self.assertRaisesRegex(ValueError, "unsupported_contract_ref"):
            parse_provider_freeform_input(verified.canonical_input)

    def test_rejects_feed_response_identity_disagreement(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        cases = (
            ({"job_ref": "job:other"}, "job_ref_mismatch"),
            ({"input_schema_id": "nmr.job.other.v1"}, "invalid_input_schema_id"),
            ({"input_fingerprint": "sha256:" + "0" * 64}, "input_fingerprint_mismatch"),
            ({"input_byte_length": len(raw_input) - 1}, "input_byte_length_mismatch"),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(UpstreamProtocolError) as caught:
                    parse_job_input_read_response(_response(feed, raw_input, **change), feed=feed)
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_decoded_byte_identity_disagreement(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        other = raw_input + b" "
        cases = (
            (
                {"canonical_input_base64": b64encode(other).decode("ascii")},
                "decoded_input_byte_length_mismatch",
            ),
            (
                {
                    "canonical_input_base64": b64encode(b"x" * len(raw_input)).decode("ascii")
                },
                "decoded_input_fingerprint_mismatch",
            ),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(UpstreamProtocolError) as caught:
                    parse_job_input_read_response(_response(feed, raw_input, **change), feed=feed)
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_response_syntax_shape_and_encoding(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        cases = (
            (b'{"schema_id": "x"}', "invalid_response_json"),
            (canonical_json_bytes({"schema_id": "x"}), "invalid_response_shape"),
            (
                _response(feed, raw_input, schema_id="nmr.provider.other.v1"),
                "wrong_response_schema_id",
            ),
            (
                _response(feed, raw_input, canonical_input_base64="abc="),
                "decoded_input_byte_length_mismatch",
            ),
            (
                _response(feed, raw_input, canonical_input_base64="a b"),
                "invalid_canonical_input_base64",
            ),
        )
        for response, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(UpstreamProtocolError) as caught:
                    parse_job_input_read_response(response, feed=feed)
                self.assertEqual(caught.exception.reason, reason)

    def test_errors_do_not_echo_private_upstream_values(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        with self.assertRaises(UpstreamProtocolError) as caught:
            parse_job_input_read_response(
                _response(feed, raw_input, job_ref="job:private_secret"),
                feed=feed,
            )
        self.assertNotIn("private", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_response_bound_is_the_exact_worst_case(self) -> None:
        max_input = canonical_json_bytes(
            {
                "schema_id": "nmr.job.specification.v1",
                "specification": {
                    "contract_ref": "magnet.e01.freeform.v1",
                    "text": "a" * 65_428,
                },
            }
        )
        feed = _facts(max_input, job_ref="j:" + "a" * 1_022)
        response = _response(feed, max_input)
        self.assertEqual(len(max_input), MAX_UPSTREAM_CANONICAL_INPUT_BYTES)
        self.assertEqual(len(response), MAX_JOB_INPUT_READ_RESPONSE_BYTES)
        verified = parse_job_input_read_response(response, feed=feed)
        with self.assertRaisesRegex(ValueError, "input_too_large"):
            parse_provider_freeform_input(verified.canonical_input)

        with self.assertRaises(UpstreamProtocolError) as caught:
            parse_job_input_read_response(response + b"x", feed=feed)
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_verified_value_rejects_unmeasured_construction(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        with self.assertRaises(UpstreamProtocolError) as caught:
            VerifiedCanonicalJobInput(
                job_ref=feed.job_ref,
                input_fingerprint=feed.input_fingerprint,
                input_byte_length=feed.input_byte_length,
                canonical_input=raw_input + b" ",
            )
        self.assertEqual(caught.exception.reason, "canonical_input_byte_length_mismatch")

    def test_rejects_wrong_feed_carrier_and_invalid_feed_values(self) -> None:
        raw_input = _canonical_input()
        with self.assertRaises(UpstreamProtocolError) as caught:
            parse_job_input_read_response(b"{}", feed=None)  # type: ignore[arg-type]
        self.assertEqual(caught.exception.reason, "feed_facts_type")

        for change, reason in (
            ({"job_ref": "bad"}, "invalid_job_ref"),
            ({"input_fingerprint": "private"}, "invalid_input_fingerprint"),
            ({"input_byte_length": True}, "invalid_input_byte_length"),
        ):
            values = {
                "job_ref": "job:one",
                "input_schema_id": "nmr.job.specification.v1",
                "input_fingerprint": "sha256:" + sha256(raw_input).hexdigest(),
                "input_byte_length": len(raw_input),
            }
            with self.subTest(reason=reason):
                with self.assertRaises(UpstreamProtocolError) as caught:
                    AdmittedFeedInputFacts(**(values | change))  # type: ignore[arg-type]
                self.assertEqual(caught.exception.reason, reason)
                self.assertNotIn("private", str(caught.exception))

    def test_rejects_noncanonical_base64_and_invalid_decoded_input(self) -> None:
        raw_input = _canonical_input()
        feed = _facts(raw_input)
        with self.assertRaises(UpstreamProtocolError) as caught:
            parse_job_input_read_response(
                _response(feed, raw_input, canonical_input_base64="AB=="),
                feed=feed,
            )
        self.assertEqual(caught.exception.reason, "noncanonical_input_base64")

        for decoded, reason in (
            (b"x" * len(raw_input), "invalid_canonical_input"),
            (
                canonical_json_bytes({"schema_id": "nmr.job.other.v1"}),
                "decoded_input_schema_id_mismatch",
            ),
        ):
            decoded_feed = _facts(decoded)
            with self.subTest(reason=reason):
                with self.assertRaises(UpstreamProtocolError) as caught:
                    parse_job_input_read_response(
                        _response(decoded_feed, decoded),
                        feed=decoded_feed,
                    )
                self.assertEqual(caught.exception.reason, reason)


if __name__ == "__main__":
    unittest.main()
