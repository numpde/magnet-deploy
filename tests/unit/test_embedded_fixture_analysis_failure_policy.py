"""Prove the embedded fixture's complete classified-failure policy."""

import unittest

from magnet_provider.analysis_contract import ClassifiedAnalysisFailure
from magnet_provider_bindings.embedded_fixture.analysis_failure_policy import (
    EmbeddedFixtureFailureKind,
    POLICY_PATH,
    parse_embedded_fixture_analysis_failure_policy,
)


class EmbeddedFixtureAnalysisFailurePolicyTests(unittest.TestCase):
    def test_reviewed_policy_publishes_the_exact_blank_input_failure(self) -> None:
        self.assertEqual(
            tuple(EmbeddedFixtureFailureKind),
            (EmbeddedFixtureFailureKind.BLANK_INPUT,),
        )

        policy = parse_embedded_fixture_analysis_failure_policy(
            POLICY_PATH.read_bytes()
        )
        failure = policy.resolve(
            ClassifiedAnalysisFailure(
                EmbeddedFixtureFailureKind.BLANK_INPUT.value
            )
        )

        self.assertEqual(
            (failure.failure_code, failure.failure_message),
            (
                "input_rejected",
                "The submitted analysis input must contain non-whitespace text.",
            ),
        )

    def test_parser_requires_exact_bytes(self) -> None:
        with self.assertRaises(ValueError) as rejected:
            parse_embedded_fixture_analysis_failure_policy(bytearray())

        self.assertIs(type(rejected.exception), ValueError)

    def test_parser_rejects_every_malformed_policy_shape(self) -> None:
        malformed = (
            b"\xff",
            b"[",
            b"",
            b"failures = 1\n",
            b"[other]\n",
            b"[failures]\n",
            b"[failures.unknown]\nsubmit_failure_to_api = true\n"
            b'failure_code = "input_rejected"\n'
            b'failure_message = "message"\n',
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n",
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n"
            b'failure_code = "input_rejected"\n'
            b'failure_message = "message"\nextra = true\n',
            b"[failures.blank_input]\nsubmit_failure_to_api = false\n",
            b'[failures.blank_input]\nsubmit_failure_to_api = "true"\n'
            b'failure_code = "input_rejected"\n'
            b'failure_message = "message"\n',
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n"
            b'failure_code = ""\nfailure_message = "message"\n',
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n"
            b'failure_code = "input_rejected"\nfailure_message = ""\n',
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n"
            b'failure_code = "input_rejected"\n'
            b"forward_failure_message = true\n",
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n"
            b'failure_code = "input_rejected"\n'
            b'failure_message = "message"\n'
            b"[failures.blank_input]\nsubmit_failure_to_api = true\n",
        )
        for raw in malformed:
            with self.subTest(raw=raw), self.assertRaises(ValueError) as rejected:
                parse_embedded_fixture_analysis_failure_policy(raw)
            self.assertIs(type(rejected.exception), ValueError)


if __name__ == "__main__":
    unittest.main()
