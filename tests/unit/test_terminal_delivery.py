"""Prove live terminal delivery and command-bound reconciliation."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import unittest
from unittest.mock import patch

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptUnavailable,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)
from magnet_provider.run_outcome import (
    CompleteDeliveryUncertainty,
    CompleteReconciliationNeeded,
    FailDeliveryUncertainty,
    FailReconciliationNeeded,
    FatalRunError,
    TerminalDeliveryEvidenceReason,
)
from magnet_provider.terminal_delivery import (
    deliver_terminal_command,
    is_terminal_command,
    terminal_command_sha256,
)


PROVIDER_ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
CANONICAL_RESULT = canonical_json_bytes({"result": "exact"})
RESULT_FINGERPRINT = "sha256:" + sha256(CANONICAL_RESULT).hexdigest()
ANALYSIS_RESULT_REF = "analysis_result:sha256:" + sha256(
    canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "result_fingerprint": RESULT_FINGERPRINT,
            "result_schema_id": RESULT_SCHEMA_ID,
        }
    )
).hexdigest()
FAILURE_CODE = "model_output_invalid"
FAILURE_MESSAGE = "Model output did not satisfy the release contract."


def _complete_command() -> PreparedAttemptComplete:
    return prepare_attempt_complete(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        result_schema_id=RESULT_SCHEMA_ID,
        canonical_result=CANONICAL_RESULT,
    )


def _fail_command() -> PreparedAttemptFail:
    return prepare_attempt_fail(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        failure_code=FAILURE_CODE,
        failure_message=FAILURE_MESSAGE,
    )


def _complete_response(**changes: object) -> bytes:
    return canonical_json_bytes(
        {
            "analysis_result_ref": ANALYSIS_RESULT_REF,
            "committed_at": "2026-07-13T12:35:00Z",
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "replayed": False,
            "result_byte_length": len(CANONICAL_RESULT),
            "result_fingerprint": RESULT_FINGERPRINT,
            "result_schema_id": RESULT_SCHEMA_ID,
            "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
        }
        | changes
    )


def _fail_response(**changes: object) -> bytes:
    return canonical_json_bytes(
        {
            "committed_at": "2026-07-13T12:35:00Z",
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "failure_code": FAILURE_CODE,
            "failure_message": FAILURE_MESSAGE,
            "replayed": False,
            "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
        }
        | changes
    )


class _Protocol:
    def __init__(self, *, complete: tuple[object, ...] = (), fail: tuple[object, ...] = ()) -> None:
        self.complete_outcomes = list(complete)
        self.fail_outcomes = list(fail)
        self.complete_commands: list[PreparedAttemptComplete] = []
        self.fail_commands: list[PreparedAttemptFail] = []

    async def complete_attempt(self, command: PreparedAttemptComplete, /) -> object:
        self.complete_commands.append(command)
        outcome = self.complete_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def fail_attempt(self, command: PreparedAttemptFail, /) -> object:
        self.fail_commands.append(command)
        outcome = self.fail_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _no_retry() -> bool:
    return False


class TerminalDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_command_membership_and_fingerprint_are_exact(self) -> None:
        for command in (_complete_command(), _fail_command()):
            with self.subTest(command=type(command).__name__):
                self.assertTrue(is_terminal_command(command))
                self.assertEqual(
                    terminal_command_sha256(command),
                    "sha256:" + sha256(command.canonical_body).hexdigest(),
                )
        self.assertFalse(is_terminal_command(object()))

    async def test_complete_and_fail_send_the_exact_live_command(self) -> None:
        cases = (
            (_complete_command(), _complete_response(), AttemptCompleteReceipt),
            (_fail_command(), _fail_response(), AttemptFailReceipt),
        )
        for command, response, receipt_type in cases:
            with self.subTest(command=type(command).__name__), patch.object(
                ProviderEventLogging, "emit", autospec=True
            ) as emit:
                client = _Protocol(
                    complete=(response,) if type(command) is PreparedAttemptComplete else (),
                    fail=(response,) if type(command) is PreparedAttemptFail else (),
                )
                result = await deliver_terminal_command(
                    command,
                    event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    provider_client=client,
                    wait_before_redelivery=_no_retry,
                )
            self.assertIs(type(result), receipt_type)
            sent = client.complete_commands or client.fail_commands
            self.assertEqual(sent, [command])
            self.assertIs(sent[0], command)
            self.assertIn(type(emit.call_args.args[1]), (_events.AttemptCompleted, _events.AttemptFailed))

    async def test_unavailability_retries_the_same_command(self) -> None:
        command = _complete_command()
        client = _Protocol(
            complete=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
                _complete_response(replayed=True),
            )
        )
        waits = 0

        async def retry() -> bool:
            nonlocal waits
            waits += 1
            return True

        result = await deliver_terminal_command(
            command,
            event_logging=ProviderEventLogging.load(),
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            provider_client=client,
            wait_before_redelivery=retry,
        )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(client.complete_commands, [command, command])
        self.assertEqual(waits, 1)

    async def test_declined_and_invalid_retry_preserve_command_bound_evidence(self) -> None:
        unavailable = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        )
        command = _fail_command()
        result = await deliver_terminal_command(
            command,
            event_logging=ProviderEventLogging.load(),
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            provider_client=_Protocol(fail=(unavailable,)),
            wait_before_redelivery=_no_retry,
        )
        self.assertIs(type(result), FailDeliveryUncertainty)
        self.assertIs(
            result.reason,
            TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
        )

        async def invalid() -> object:
            return 1

        with self.assertRaises(FatalRunError) as raised:
            await deliver_terminal_command(
                command,
                event_logging=ProviderEventLogging.load(),
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                provider_client=_Protocol(fail=(unavailable,)),
                wait_before_redelivery=invalid,  # type: ignore[arg-type]
            )
        self.assertEqual(raised.exception.reason, "terminal_redelivery_retry_result")
        self.assertEqual(raised.exception.evidence, result)

    async def test_later_delivery_facts_cannot_downgrade_commit_uncertainty(
        self,
    ) -> None:
        first = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        )
        later_outcomes = (
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
            ),
            ProviderProtocolFailure(
                ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
            ),
        )
        for later in later_outcomes:
            with self.subTest(later=type(later).__name__):
                waits = 0

                async def retry_once() -> bool:
                    nonlocal waits
                    waits += 1
                    return waits == 1

                client = _Protocol(complete=(first, later))
                delivery = deliver_terminal_command(
                    _complete_command(),
                    event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    provider_client=client,
                    wait_before_redelivery=retry_once,
                )
                if type(later) is ProviderProtocolFailure:
                    with self.assertRaises(FatalRunError) as raised:
                        await delivery
                    evidence = raised.exception.evidence
                else:
                    evidence = await delivery

                self.assertIsNotNone(evidence)
                self.assertIs(
                    evidence.reason,
                    TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
                )
                self.assertEqual(len(client.complete_commands), 2)

    async def test_callback_cutoff_and_cancellation_cross_unchanged(self) -> None:
        unavailable = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
        )
        for error in (RuntimeError("cutoff"), asyncio.CancelledError()):
            async def fail(error: BaseException = error) -> bool:
                raise error

            with self.subTest(error=type(error).__name__), self.assertRaises(type(error)):
                await deliver_terminal_command(
                    _complete_command(),
                    event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    provider_client=_Protocol(complete=(unavailable,)),
                    wait_before_redelivery=fail,
                )

    async def test_transport_and_protocol_failures_retain_commit_uncertainty(self) -> None:
        command = _complete_command()
        with self.assertRaises(FatalRunError) as raised:
            await deliver_terminal_command(
                command,
                event_logging=ProviderEventLogging.load(),
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                provider_client=_Protocol(complete=(RuntimeError("private"),)),
                wait_before_redelivery=_no_retry,
            )
        self.assertEqual(raised.exception.reason, "provider_complete_delivery_exception")
        self.assertIs(type(raised.exception.evidence), CompleteDeliveryUncertainty)

        failure = ProviderProtocolFailure(
            ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
        )
        with self.assertRaises(FatalRunError) as raised:
            await deliver_terminal_command(
                _fail_command(),
                event_logging=ProviderEventLogging.load(),
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                provider_client=_Protocol(fail=(failure,)),
                wait_before_redelivery=_no_retry,
            )
        evidence = raised.exception.evidence
        self.assertIs(type(evidence), FailReconciliationNeeded)
        self.assertIs(
            evidence.protocol_failure_reason,
            ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
        )

    async def test_conflict_is_command_specific_reconciliation(self) -> None:
        for command, expected in (
            (_complete_command(), CompleteReconciliationNeeded),
            (_fail_command(), FailReconciliationNeeded),
        ):
            client = _Protocol(
                complete=(ExecutionAttemptConflict(),)
                if type(command) is PreparedAttemptComplete
                else (),
                fail=(ExecutionAttemptConflict(),)
                if type(command) is PreparedAttemptFail
                else (),
            )
            result = await deliver_terminal_command(
                command,
                event_logging=ProviderEventLogging.load(),
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                provider_client=client,
                wait_before_redelivery=_no_retry,
            )
            self.assertIs(type(result), expected)
            self.assertIs(
                result.reason,
                TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_CONFLICT,
            )

if __name__ == "__main__":
    unittest.main()
