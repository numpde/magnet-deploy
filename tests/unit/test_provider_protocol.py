from __future__ import annotations

from dataclasses import fields
from typing import get_args
import unittest

from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ExecutionAttemptUnavailable,
    JobInputReadUnavailable,
    ProviderJobNotFound,
    ProviderProtocolContractError,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
    TerminalDeliveryOutcome,
)


class ProviderProtocolValueTests(unittest.TestCase):
    def test_exact_enum_vocabularies(self) -> None:
        self.assertEqual(
            [(item.name, item.value) for item in ProviderProtocolFailureReason],
            [
                ("INVALID_SUCCESS_ENVELOPE", "invalid_success_envelope"),
                ("UNEXPECTED_RESPONSE", "unexpected_response"),
                ("BAD_REQUEST", "bad_request"),
                ("AUTHENTICATION_FAILED", "authentication_failed"),
                ("AUTHORIZATION_DENIED", "authorization_denied"),
            ],
        )
        self.assertEqual(
            [
                (item.name, item.value)
                for item in ExecutionAttemptCommitCertainty
            ],
            [
                ("PROVEN_NOT_COMMITTED", "proven_not_committed"),
                ("COMMIT_POSSIBLE", "commit_possible"),
            ],
        )

    def test_carriers_retain_exact_frozen_slotted_shapes(self) -> None:
        expected_fields = {
            ProviderProtocolFailure: ("reason", "commit_certainty"),
            ProviderJobNotFound: (),
            JobInputReadUnavailable: (),
            ExecutionAttemptUnavailable: ("commit_certainty",),
            ExecutionAttemptNotFound: (),
            ExecutionAttemptReadUnavailable: (),
            ExecutionAttemptConflict: (),
        }
        for carrier, expected in expected_fields.items():
            with self.subTest(carrier=carrier.__name__):
                self.assertEqual(
                    tuple(field.name for field in fields(carrier)),
                    expected,
                )
                self.assertTrue(carrier.__dataclass_params__.frozen)
                self.assertEqual(carrier.__slots__, expected)

    def test_protocol_failure_requires_exact_owned_values(self) -> None:
        with self.assertRaisesRegex(
            TypeError,
            "reason must be a ProviderProtocolFailureReason",
        ):
            ProviderProtocolFailure(
                "unexpected_response",
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
            )
        with self.assertRaisesRegex(
            TypeError,
            "commit_certainty must be an ExecutionAttemptCommitCertainty",
        ):
            ProviderProtocolFailure(
                ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                "proven_not_committed",
            )

    def test_unavailable_rejects_invalid_commit_certainty(self) -> None:
        with self.assertRaises(ProviderProtocolContractError) as caught:
            ExecutionAttemptUnavailable("commit_possible")
        self.assertEqual(
            caught.exception.reason,
            "execution_attempt_commit_certainty",
        )

    def test_terminal_delivery_outcome_has_exact_membership(self) -> None:
        self.assertEqual(
            get_args(TerminalDeliveryOutcome),
            (
                bytes,
                ExecutionAttemptUnavailable,
                ExecutionAttemptNotFound,
                ExecutionAttemptConflict,
                ProviderProtocolFailure,
            ),
        )
