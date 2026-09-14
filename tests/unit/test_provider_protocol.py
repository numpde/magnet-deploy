from __future__ import annotations

from dataclasses import fields
from types import SimpleNamespace
from typing import get_args
import unittest
from unittest.mock import Mock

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
    ProviderProtocolClient,
    ProviderJobInputClient,
    ProviderAttemptStartClient,
    ProviderAttemptReadClient,
    ProviderAttemptProgressClient,
    ProviderTerminalMutationClient,
    TerminalDeliveryOutcome,
    require_provider_job_input_client,
    require_provider_attempt_start_client,
    require_provider_attempt_read_client,
    require_provider_attempt_progress_client,
    require_provider_terminal_mutation_client,
    require_provider_protocol_client,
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
            ProviderProtocolFailure: ("reason", "commit_certainty", "problem"),
            ProviderJobNotFound: ("problem",),
            JobInputReadUnavailable: (),
            ExecutionAttemptUnavailable: ("commit_certainty", "problem"),
            ExecutionAttemptNotFound: ("problem",),
            ExecutionAttemptReadUnavailable: (),
            ExecutionAttemptConflict: ("problem",),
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


class ProviderProtocolClientTests(unittest.TestCase):
    _PORTS = (
        "read_job_input",
        "start_attempt",
        "read_execution_attempt",
        "report_attempt_progress",
        "complete_attempt",
        "fail_attempt",
    )

    def test_validator_returns_exact_client_without_invoking_ports(self) -> None:
        client = SimpleNamespace(**{port: Mock() for port in self._PORTS})

        self.assertIs(require_provider_protocol_client(client), client)
        for port in self._PORTS:
            getattr(client, port).assert_not_called()

    def test_validator_rejects_each_missing_or_noncallable_port(self) -> None:
        for port in self._PORTS:
            for invalid in (None, object()):
                with self.subTest(port=port, invalid=invalid):
                    ports = {name: Mock() for name in self._PORTS}
                    if invalid is None:
                        del ports[port]
                    else:
                        ports[port] = invalid
                    with self.assertRaises(TypeError):
                        require_provider_protocol_client(SimpleNamespace(**ports))

    def test_narrow_validators_own_only_their_ports(self) -> None:
        cases = (
            (ProviderJobInputClient, require_provider_job_input_client, ("read_job_input",)),
            (ProviderAttemptStartClient, require_provider_attempt_start_client, ("start_attempt",)),
            (ProviderAttemptReadClient, require_provider_attempt_read_client, ("read_execution_attempt",)),
            (ProviderAttemptProgressClient, require_provider_attempt_progress_client, ("report_attempt_progress",)),
            (ProviderTerminalMutationClient, require_provider_terminal_mutation_client, ("complete_attempt", "fail_attempt")),
        )
        for _protocol, validator, owned in cases:
            with self.subTest(owned=owned):
                client = SimpleNamespace(**{name: Mock() for name in owned})
                self.assertIs(validator(client), client)
                for name in owned:
                    getattr(client, name).assert_not_called()
                for name in self._PORTS:
                    if name not in owned:
                        broken = SimpleNamespace(**{owned_name: Mock() for owned_name in owned})
                        setattr(broken, name, object())
                        self.assertIs(validator(broken), broken)

    def test_complete_protocol_is_pure_composition(self) -> None:
        self.assertTrue(
            not set(self._PORTS).intersection(ProviderProtocolClient.__dict__)
        )
        for port in (
            ProviderJobInputClient,
            ProviderAttemptStartClient,
            ProviderAttemptReadClient,
            ProviderAttemptProgressClient,
            ProviderTerminalMutationClient,
        ):
            self.assertIn(port, ProviderProtocolClient.__mro__)
