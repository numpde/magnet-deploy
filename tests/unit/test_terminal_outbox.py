"""Verify durable terminal evidence before allowing or retiring network effects."""
import tempfile
import sqlite3
from pathlib import Path
import unittest
from unittest.mock import patch

from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError, DurableTerminalClient
from magnet_provider.terminal_delivery import deliver_terminal_command
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_protocol import ProviderProtocolFailure, ProviderProtocolFailureReason, ExecutionAttemptCommitCertainty
from magnet_provider.run_outcome import FatalRunError, TerminalDeliveryEvidenceReason
import test_terminal_delivery as fixture


class TerminalOutboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name) / "terminal"

    def open(self):
        store = TerminalOutbox(self.directory, binding="provider|origin")
        self.addCleanup(store.close)
        return store

    def test_reopen_restores_exact_command_and_excludes_second_owner(self):
        store = self.open()
        command = fixture._complete_command()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
        with self.assertRaises(TerminalOutboxError):
            self.open()
        store.close()
        self.assertEqual(self.open().records(), ((fixture.PROVIDER_ATTEMPT_KEY, command, "pending"),))

    def test_changed_body_and_other_provider_cannot_adopt_record(self):
        store = self.open()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, fixture._complete_command())
        with self.assertRaises(TerminalOutboxError):
            store.retain(fixture.PROVIDER_ATTEMPT_KEY, fixture._fail_command())
        store.close()
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.directory, binding="another-provider")

    async def test_later_refusal_preserves_uncertainty_and_holds_exact_body(self):
        store = self.open()
        command = fixture._complete_command()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
        store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
        store.close()
        store = self.open()
        refusal = ProviderProtocolFailure(ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                                          ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED)
        client = DurableTerminalClient(fixture._Protocol(complete=(refusal,)), store)
        with self.assertRaises(FatalRunError) as caught:
            await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
                provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, provider_client=client,
                wait_before_redelivery=fixture._no_retry)
        self.assertIs(caught.exception.evidence.reason, TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE)
        self.assertEqual(store.records(), ((fixture.PROVIDER_ATTEMPT_KEY, command, "held"),))
        with self.assertRaises(TerminalOutboxError):
            await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
                provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, provider_client=client,
                wait_before_redelivery=fixture._no_retry)
        self.assertEqual(len(client.complete_commands), 1)

    async def test_only_validated_receipt_retires_and_storage_failure_prevents_send(self):
        store = self.open()
        command = fixture._complete_command()
        client = DurableTerminalClient(fixture._Protocol(complete=(fixture._complete_response(),)), store)
        with patch.object(store, "retain", side_effect=TerminalOutboxError("disk full")):
            with self.assertRaises(TerminalOutboxError):
                await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, provider_client=client,
                    wait_before_redelivery=fixture._no_retry)
        self.assertEqual(client.complete_commands, [])
        await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
            provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, provider_client=client,
            wait_before_redelivery=fixture._no_retry)
        store.close()
        self.assertEqual(self.open().records(), ())


    def test_corrupted_confirmed_receipt_cannot_hide_pending_delivery(self):
        store = self.open()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, fixture._complete_command())
        store.close()
        for receipt in (None, b'{}', fixture._complete_response(execution_attempt_ref="execution_attempt:sha256:" + "9" * 64)):
            with self.subTest(receipt=receipt), sqlite3.connect(self.directory / "terminal.sqlite3") as connection:
                connection.execute("UPDATE terminal SET state='confirmed', receipt=?", (receipt,))
            with self.subTest(receipt=receipt), self.assertRaises(TerminalOutboxError):
                accepted = self.open()
                accepted.close()

    def test_integrity_failure_poison_survives_apparent_repair(self):
        store = self.open()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, fixture._complete_command())
        with store._db:
            store._db.execute("UPDATE terminal SET state='invalid'")
        with self.assertRaises(TerminalOutboxError):
            store.records()
        with store._db:
            store._db.execute("UPDATE terminal SET state='pending'")
        with self.assertRaises(TerminalOutboxError):
            store.retain("magnet-provider.v1:" + "f" * 64, fixture._complete_command())

    async def test_real_adapter_retains_distinct_conflict_constraints(self):
        import httpx
        import test_provider_http as http_fixture
        cases = (
            ("execution_attempt_outcome_expired", "do_not_resend"),
            ("execution_attempt_completion_replay_mismatch", "reconcile_original"),
            ("operation_conflict", "reconcile_state"),
        )
        for code, action in cases:
            with self.subTest(code=code):
                async def respond(request):
                    return http_fixture._problem_response(409, document_updates={"code": code})
                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
                    result = await http_fixture._client(transport).complete_attempt(fixture._complete_command())
                problem = getattr(result, "problem", None)
                self.assertIsNotNone(problem, "Lifecycle recovery must retain the shared interpretation")
                self.assertTrue(problem.verified)
                self.assertEqual(problem.conflict_action, action)
                self.assertEqual(problem.header_request_id, "request:test")

    async def test_first_verified_no_change_is_not_prior_uncertainty(self):
        import httpx
        import test_provider_http as http_fixture
        store = self.open()
        async def respond(request):
            return http_fixture._problem_response(401)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            client = DurableTerminalClient(http_fixture._client(transport), store)
            with self.assertRaises(FatalRunError) as caught:
                await deliver_terminal_command(fixture._complete_command(), event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, provider_client=client,
                    wait_before_redelivery=fixture._no_retry)
        self.assertIs(caught.exception.evidence.reason, TerminalDeliveryEvidenceReason.DELIVERY_PROVEN_NOT_COMMITTED)

    async def test_restart_conflict_recovery_only_reads_through_outage(self):
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.terminal_reconciliation import reconcile_terminal_command
        from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
        from magnet_provider.canonical_json import canonical_json_bytes
        command = fixture._complete_command()
        store = self.open()
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
        store.bind_job(fixture.PROVIDER_ATTEMPT_KEY, "job:retained")
        async def refuse(request):
            return http_fixture._problem_response(409)
        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as transport:
            await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
                provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                provider_client=DurableTerminalClient(http_fixture._client(transport), store),
                wait_before_redelivery=fixture._no_retry)
        initial = store.describe(fixture.PROVIDER_ATTEMPT_KEY)
        self.assertIn("only API state reads", initial)
        self.assertIn("operation_conflict", initial)
        store.close()
        store = self.open()
        self.assertEqual(store.describe(fixture.PROVIDER_ATTEMPT_KEY), initial)
        requests = []
        async def respond(request):
            requests.append(request.method)
            if len(requests) == 1:
                return http_fixture._problem_response(503)
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=http_fixture._BytesStream((canonical_json_bytes({
                "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID, "execution_attempt_ref": command.execution_attempt_ref,
                "job_ref": "job:retained", "state": "expired", "job_state": "open",
            }),)))
        async def retry():
            return True
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            with self.assertLogs("magnet_provider", level="WARNING") as output:
                await reconcile_terminal_command(command, provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                    provider_client=DurableTerminalClient(http_fixture._client(transport), store), wait_before_read=retry)
        self.assertEqual(requests, ["GET", "GET"])
        self.assertEqual(store.records()[0][2], "held")
        self.assertIn("not a matching terminal receipt", "\n".join(output.output))
        self.assertEqual(store.records()[0][1].canonical_body, command.canonical_body)
        after_read = store.describe(fixture.PROVIDER_ATTEMPT_KEY)
        store.close()
        store = self.open()
        self.assertEqual(store.describe(fixture.PROVIDER_ATTEMPT_KEY), after_read)
        self.assertIn("Observed API Attempt state=expired", after_read)

    async def test_unverified_conflict_cannot_authorize_read_recovery(self):
        import httpx
        import test_provider_http as http_fixture
        store = self.open()
        async def respond(request):
            return http_fixture._problem_response(409, request_id_header="different")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            with self.assertRaises(FatalRunError):
                await deliver_terminal_command(fixture._complete_command(), event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                    provider_client=DurableTerminalClient(http_fixture._client(transport), store),
                    wait_before_redelivery=fixture._no_retry)
        self.assertEqual(store.records()[0][2], "held")
        self.assertIn("evidence unverified", store.describe(fixture.PROVIDER_ATTEMPT_KEY))
        evidence = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)['api_evidence']
        self.assertEqual(evidence['status'], 409)
        self.assertEqual(evidence['rejection'], 'request_id_mismatch')
        self.assertIsNone(evidence['current_send_effect'])
        self.assertIsNone(evidence['recovery_mode'])
        self.assertIn('request_id_mismatch', store.describe(fixture.PROVIDER_ATTEMPT_KEY))

    async def test_operator_inspection_distinguishes_same_status_evidence_after_reopen(self):
        import httpx
        import test_provider_http as http_fixture
        store = self.open()
        command = fixture._complete_command()
        descriptions = []
        for problem_type, title, effect in (
            ('urn:nmr-api:problem:service-unavailable', 'Service unavailable', 'no_assertion'),
            ('urn:nmr-api:problem:mutation-outcome-unconfirmed', 'Change outcome unconfirmed', 'unconfirmed'),
        ):
            async def respond(request):
                return http_fixture._problem_response(503, document_updates={
                    'type': problem_type, 'title': title, 'code': 'service_unavailable',
                    'detail': 'The terminal operation could not be confirmed.',
                })
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
                await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(),
                    provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                    provider_client=DurableTerminalClient(http_fixture._client(transport), store),
                    wait_before_redelivery=fixture._no_retry)
            store.close()
            store = self.open()
            facts = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
            evidence = facts['api_evidence']
            self.assertEqual(evidence.get('problem_type'), problem_type)
            self.assertEqual(evidence.get('title'), title)
            self.assertEqual(evidence.get('status'), 503)
            self.assertEqual(evidence.get('current_send_effect'), effect)
            self.assertEqual(evidence.get('recovery_mode'), 'exact_completion')
            self.assertEqual(facts['send_certainty'], 'may_have_committed')
            self.assertEqual(store.records()[0][1].canonical_body, command.canonical_body)
            description = store.describe(fixture.PROVIDER_ATTEMPT_KEY)
            self.assertIn(problem_type, description)
            self.assertIn(effect, description)
            descriptions.append(description)
        self.assertNotEqual(*descriptions)
