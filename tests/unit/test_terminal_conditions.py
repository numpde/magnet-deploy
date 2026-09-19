"""Terminal conditions are disposable observations, never terminal receipts."""
import tempfile
from pathlib import Path
import unittest
import test_terminal_delivery as fixture
from magnet_provider.attempt_progress import AttemptProgressPhase, prepare_attempt_progress
from magnet_provider.provider_protocol import ExecutionAttemptUnavailable, ExecutionAttemptCommitCertainty
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.terminal_outbox import TerminalOutbox, DurableTerminalClient
from magnet_provider.terminal_delivery import deliver_terminal_command


class Conditions(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_failed_terminal_and_reopen_preserves_phase_and_bytes(self):
        for phase, command, receipt in ((AttemptProgressPhase.PREPARING, fixture._fail_command(), fixture._fail_response()),
                                        (AttemptProgressPhase.RUNNING, fixture._complete_command(), fixture._complete_response())):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temporary:
                store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
                calls = []
                class Client(fixture._Protocol):
                    async def report_attempt_progress(self, command):
                        calls.append(('progress', command))
                        return b'{}'  # A malformed progress receipt must not affect terminal recovery.
                    async def complete_attempt(self, command):
                        calls.append(('terminal', command))
                        return await super().complete_attempt(command)
                    async def fail_attempt(self, command):
                        calls.append(('terminal', command))
                        return await super().fail_attempt(command)
                unavailable = ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE)
                raw = Client(complete=(unavailable, receipt), fail=(unavailable, receipt))
                client = DurableTerminalClient(raw, store)
                await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref, phase=phase, condition_code=None))
                store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
                store.close()
                store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
                self.addCleanup(store.close)
                client = DurableTerminalClient(raw, store)
                calls.clear()
                async def retry():
                    self.assertTrue(store.prior_uncertainty(fixture.PROVIDER_ATTEMPT_KEY))
                    return True
                await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(), provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                                               provider_client=client, wait_before_redelivery=retry)
                self.assertEqual([kind for kind, _ in calls], ['terminal', 'progress', 'terminal'])
                self.assertEqual(calls[1][1].phase, phase)
                self.assertEqual(calls[1][1].condition_code, 'terminal_report_delivery_retryable')
                self.assertEqual(calls[0][1].canonical_body, calls[2][1].canonical_body)
                self.assertEqual(store.records(), ())

    async def test_legacy_missing_phase_does_not_guess_or_publish(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
            self.addCleanup(store.close)
            raw = fixture._Protocol(complete=(ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE), fixture._complete_response()))
            async def retry(): return True
            await deliver_terminal_command(fixture._complete_command(), event_logging=ProviderEventLogging.load(), provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                                           provider_client=DurableTerminalClient(raw, store), wait_before_redelivery=retry)
            self.assertEqual(len(raw.complete_commands), 2)

    async def test_disposable_observation_never_changes_retained_terminal_evidence(self):
        from magnet_provider.terminal_conditions import publish_terminal_condition
        from magnet_provider.provider_protocol import ExecutionAttemptConflict
        for response in (b'{}', ExecutionAttemptConflict(), OSError('disconnected')):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as temporary:
                store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
                self.addCleanup(store.close)
                command = fixture._complete_command()
                class Client(fixture._Protocol):
                    async def report_attempt_progress(self, observation):
                        if isinstance(response, Exception): raise response
                        return response
                client = DurableTerminalClient(Client(), store)
                # Record local phase through the normal observation boundary.
                try:
                    await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref,
                        phase=AttemptProgressPhase.RUNNING, condition_code=None))
                except OSError:
                    pass
                store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
                store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
                store.hold(fixture.PROVIDER_ATTEMPT_KEY)
                before = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
                await publish_terminal_condition(client, fixture.PROVIDER_ATTEMPT_KEY, command, 'held')
                self.assertEqual(store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY), before)
                self.assertTrue(store.prior_uncertainty(fixture.PROVIDER_ATTEMPT_KEY))

    async def test_stopped_retry_does_not_claim_automatic_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
            self.addCleanup(store.close)
            observations = []
            class Client(fixture._Protocol):
                async def report_attempt_progress(self, command):
                    observations.append(command)
                    return b'{}'
            raw = Client(complete=(ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),))
            client = DurableTerminalClient(raw, store)
            await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=fixture.EXECUTION_ATTEMPT_REF,
                phase=AttemptProgressPhase.RUNNING, condition_code=None))
            observations.clear()
            await deliver_terminal_command(fixture._complete_command(), event_logging=ProviderEventLogging.load(), provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                provider_client=client, wait_before_redelivery=fixture._no_retry)
            self.assertEqual(observations, [])
            self.assertEqual(store.records()[0][2], 'pending')

    async def test_reconciliation_reopen_updates_to_held_and_closed_state_suppresses_observation(self):
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.canonical_json import canonical_json_bytes
        from magnet_provider.terminal_reconciliation import reconcile_terminal_command
        from magnet_provider.terminal_conditions import publish_terminal_condition
        for state in ('in_progress', 'expired'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary) / 'journal'
                store = TerminalOutbox(directory, binding='provider|origin')
                command = fixture._complete_command()
                async def refuse(request): return http_fixture._problem_response(409)
                async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as transport:
                    client = DurableTerminalClient(http_fixture._client(transport), store)
                    await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref,
                        phase=AttemptProgressPhase.RUNNING, condition_code=None))
                    store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
                    store.bind_job(fixture.PROVIDER_ATTEMPT_KEY, 'job:retained')
                    await deliver_terminal_command(command, event_logging=ProviderEventLogging.load(), provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                        provider_client=client, wait_before_redelivery=fixture._no_retry)
                store.close()
                store = TerminalOutbox(directory, binding='provider|origin')
                calls = []
                read_count = 0
                async def respond(request):
                    nonlocal read_count
                    import json
                    calls.append((request.method, json.loads(request.content) if request.content else None))
                    if request.method == 'PUT': return http_fixture._problem_response(409)
                    read_count += 1
                    if read_count == 1: return http_fixture._problem_response(503)
                    return httpx.Response(200, headers={'content-type': 'application/json'}, stream=http_fixture._BytesStream((canonical_json_bytes({
                        'schema_id': 'nmr.provider.execution_attempt_read_response.v1', 'execution_attempt_ref': command.execution_attempt_ref,
                        'job_ref': 'job:retained', 'state': state, 'job_state': 'open'}),)))
                async def retry(): return True
                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
                    await reconcile_terminal_command(command, provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY,
                        provider_client=DurableTerminalClient(http_fixture._client(transport), store), wait_before_read=retry)
                self.assertEqual([method for method, _ in calls], ['GET', 'PUT', 'GET'] + (['PUT'] if state == 'in_progress' else []))
                self.assertEqual(calls[1][1]['condition_code'], 'terminal_report_delivery_reconciling')
                if state == 'in_progress': self.assertEqual(calls[-1][1]['condition_code'], 'terminal_report_delivery_held')
                before = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
                store.close()
                store = TerminalOutbox(directory, binding='provider|origin')
                self.addCleanup(store.close)
                calls.clear()
                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
                    await publish_terminal_condition(DurableTerminalClient(http_fixture._client(transport), store),
                        fixture.PROVIDER_ATTEMPT_KEY, command, 'held')
                self.assertEqual(len(calls), 1 if state == 'in_progress' else 0)
                if calls: self.assertEqual(calls[0][1]['condition_code'], 'terminal_report_delivery_held')
                self.assertEqual(store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY), before)

    async def test_accepted_condition_receipt_is_not_terminal_confirmation(self):
        from magnet_provider.terminal_conditions import publish_terminal_condition
        from magnet_provider.canonical_json import canonical_json_bytes
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
            self.addCleanup(store.close)
            command = fixture._fail_command()
            class Client(fixture._Protocol):
                async def report_attempt_progress(self, observation):
                    return canonical_json_bytes({'schema_id': 'nmr.provider.execution_attempt_progress_response.v1',
                        'execution_attempt_ref': observation.execution_attempt_ref, 'phase': observation.phase.value,
                        'condition_code': observation.condition_code, 'updated_at': '2026-09-19T12:00:00Z'})
            client = DurableTerminalClient(Client(), store)
            await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref,
                phase=AttemptProgressPhase.PREPARING, condition_code=None))
            store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
            store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
            store.hold(fixture.PROVIDER_ATTEMPT_KEY)
            before = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
            with self.assertLogs('magnet_provider', level='WARNING') as output:
                await publish_terminal_condition(client, fixture.PROVIDER_ATTEMPT_KEY, command, 'held')
            self.assertIn('does not confirm terminal delivery', '\n'.join(output.output))
            self.assertEqual(store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY), before)

    def test_existing_database_upgrade_preserves_terminal_and_archive_selection(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'journal'
            store = TerminalOutbox(directory, binding='provider|origin')
            command = fixture._complete_command()
            store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
            store.hold(fixture.PROVIDER_ATTEMPT_KEY)
            before = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
            store.close()
            with sqlite3.connect(directory / 'terminal.sqlite3') as database:
                database.execute('DROP TABLE terminal_phase')
            store = TerminalOutbox(directory, binding='provider|origin')
            self.addCleanup(store.close)
            self.assertIsNone(store.reporting_phase(command.execution_attempt_ref))
            self.assertEqual(store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY), before)

    async def test_abandoned_attempt_uses_same_exact_delivery_and_conditions(self):
        import asyncio
        from types import SimpleNamespace
        from magnet_provider.provider_attempt_recovery import _fail_abandoned_attempt
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
            self.addCleanup(store.close)
            command = fixture._fail_command()
            calls = []
            class Client(fixture._Protocol):
                async def report_attempt_progress(self, command):
                    calls.append(('progress', command))
                    return b'{}'
                async def fail_attempt(self, command):
                    calls.append(('terminal', command))
                    return await super().fail_attempt(command)
            client = DurableTerminalClient(Client(fail=(ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED), fixture._fail_response())), store)
            await client.report_attempt_progress(prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref,
                phase=AttemptProgressPhase.PREPARING, condition_code=None))
            raw = client.client
            store.close()
            store = TerminalOutbox(Path(temporary) / 'journal', binding='provider|origin')
            self.addCleanup(store.close)
            client = DurableTerminalClient(raw, store)
            calls.clear()
            async def pace(stop, interval): return False
            from unittest.mock import patch
            from magnet_provider.provider_events import AttemptFailed
            from magnet_provider.attempt_outcome import parse_attempt_fail_response
            availability = []
            with patch.object(ProviderEventLogging, 'emit', autospec=True) as emit:
                await _fail_abandoned_attempt(SimpleNamespace(provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, job_ref='job:retained'), command,
                    provider_client=client, stop_event=asyncio.Event(), pace=pace, retry_interval=1,
                    report_unavailable=lambda name: availability.append(('unavailable', name)),
                    report_recovered=lambda name: availability.append(('recovered', name)))
            receipt = parse_attempt_fail_response(fixture._fail_response(), command=command)
            self.assertEqual([call.args[1] for call in emit.call_args_list if type(call.args[1]) is AttemptFailed], [AttemptFailed(
                provider_attempt_key=fixture.PROVIDER_ATTEMPT_KEY, execution_attempt_ref=receipt.execution_attempt_ref,
                failure_code=command.failure_code, committed_at=receipt.committed_at, replayed=receipt.replayed)])
            self.assertEqual(availability, [('unavailable', 'attempt_fail'), ('recovered', 'attempt_fail')])
            self.assertEqual([kind for kind, _ in calls], ['terminal', 'progress', 'terminal'])
            self.assertEqual(calls[1][1].condition_code, 'terminal_report_delivery_retryable')
            self.assertEqual(calls[0][1].canonical_body, calls[2][1].canonical_body)
            self.assertEqual(store.records(), ())
