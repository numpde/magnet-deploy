"""Operator archive admission proves closure without publishing retained work."""
import json
import unittest
from unittest.mock import AsyncMock, Mock
import test_terminal_delivery as fixture
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.terminal_outbox import TerminalOutboxError

JOB = 'job:one'
DIGEST = 'sha256:' + '4' * 64

class ArchiveCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_read_archives_and_explains_undelivered_work(self):
        from magnet_provider.journal_archive import archive_closed
        for state in ('succeeded', 'failed', 'expired'):
            store = Mock()
            store.archive_selection.return_value = (fixture._complete_command(), JOB, {})
            store.archive_closed.return_value = {'archive_key': fixture.PROVIDER_ATTEMPT_KEY,
                'record_digest': DIGEST, 'execution_attempt_ref': fixture.EXECUTION_ATTEMPT_REF,
                'observed_state': state, 'archive_database': '/var/lib/magnet-provider/terminal/terminal.sqlite3'}
            api = Mock(read_execution_attempt=AsyncMock(return_value=canonical_json_bytes({
                'schema_id': 'nmr.provider.execution_attempt_read_response.v1',
                'execution_attempt_ref': fixture.EXECUTION_ATTEMPT_REF, 'job_ref': JOB,
                'state': state, 'job_state': 'closed'})))
            result = await archive_closed(store, api, fixture.PROVIDER_ATTEMPT_KEY,
                fixture.EXECUTION_ATTEMPT_REF, DIGEST, 'Investigated retained work.')
            self.assertEqual(result['delivery'], 'unconfirmed')
            self.assertEqual(result['current_automation'], 'stopped')
            self.assertIn('restart', result['next_action'])
            api.read_execution_attempt.assert_awaited_once_with(fixture.EXECUTION_ATTEMPT_REF)
            api.complete_attempt.assert_not_called()
            api.fail_attempt.assert_not_called()
            store.archive_closed.assert_called_once()

    async def test_stale_selection_has_zero_requests(self):
        from magnet_provider.journal_archive import archive_closed
        store, api = Mock(), Mock(read_execution_attempt=AsyncMock())
        store.archive_selection.side_effect = ValueError('stale selection')
        with self.assertRaises(ValueError):
            await archive_closed(store, api, fixture.PROVIDER_ATTEMPT_KEY,
                fixture.EXECUTION_ATTEMPT_REF, DIGEST, 'Investigated.')
        api.read_execution_attempt.assert_not_called()
        store.archive_closed.assert_not_called()

    async def test_unverified_or_live_read_and_invalid_reason_never_archive(self):
        from magnet_provider.journal_archive import archive_closed
        from magnet_provider.provider_protocol import ExecutionAttemptNotFound, ExecutionAttemptReadUnavailable
        good = {'schema_id': 'nmr.provider.execution_attempt_read_response.v1',
            'execution_attempt_ref': fixture.EXECUTION_ATTEMPT_REF, 'job_ref': JOB,
            'state': 'expired', 'job_state': 'closed'}
        for raw in (ExecutionAttemptNotFound(), ExecutionAttemptReadUnavailable(), b'garbage',
                canonical_json_bytes({**good, 'state': 'in_progress'}),
                canonical_json_bytes({**good, 'job_ref': 'job:two'}),
                canonical_json_bytes({**good, 'execution_attempt_ref': 'execution_attempt:sha256:' + '7' * 64})):
            store = Mock()
            store.archive_selection.return_value = (fixture._complete_command(), JOB, {})
            api = Mock(read_execution_attempt=AsyncMock(return_value=raw))
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                await archive_closed(store, api, fixture.PROVIDER_ATTEMPT_KEY,
                    fixture.EXECUTION_ATTEMPT_REF, DIGEST, 'Investigated.')
            store.archive_closed.assert_not_called()
        for reason in ('', ' ', 'x' * 2049, 'bad\nreason', 'bad\u2028reason'):
            store, api = Mock(), Mock(read_execution_attempt=AsyncMock())
            with self.assertRaises(TerminalOutboxError):
                await archive_closed(store, api, fixture.PROVIDER_ATTEMPT_KEY,
                    fixture.EXECUTION_ATTEMPT_REF, DIGEST, reason)
            store.archive_selection.assert_not_called()
            api.read_execution_attempt.assert_not_called()

    def test_archive_output_rejects_payload_and_missing_operator_facts(self):
        from magnet_provider.inspection_document import validate_archive_document
        for document in ({'body': 'private'}, {'schema_id': 'magnet.journal_archive.v1'}):
            with self.assertRaises(ValueError):
                validate_archive_document(document)

    async def test_real_store_and_signed_read_keep_exact_command_and_emit_operator_output(self):
        import tempfile
        from pathlib import Path
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.journal_archive import archive_closed
        from magnet_provider.terminal_outbox import TerminalOutbox
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'terminal', binding='https://api.example|provider:one')
            self.addCleanup(store.close)
            command = fixture._complete_command()
            store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
            store.bind_job(fixture.PROVIDER_ATTEMPT_KEY, JOB)
            store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
            store.hold(fixture.PROVIDER_ATTEMPT_KEY)
            digest = store.record_digest(fixture.PROVIDER_ATTEMPT_KEY)
            calls = []
            def response(request):
                calls.append(request)
                return httpx.Response(200, headers={'content-type': 'application/json'}, stream=http_fixture._BytesStream((canonical_json_bytes({'schema_id': 'nmr.provider.execution_attempt_read_response.v1',
                    'execution_attempt_ref': fixture.EXECUTION_ATTEMPT_REF, 'job_ref': JOB,
                    'state': 'expired', 'job_state': 'closed'}),)), request=request)
            async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
                result = await archive_closed(store, http_fixture._client(transport),
                    fixture.PROVIDER_ATTEMPT_KEY, fixture.EXECUTION_ATTEMPT_REF, digest,
                    'Investigated expiry; preserve pending computation.')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0].method, 'GET')
            self.assertIn('signature', calls[0].headers)
            self.assertEqual(store.records(), ())
            self.assertEqual(store.archive_selection(fixture.PROVIDER_ATTEMPT_KEY,
                fixture.EXECUTION_ATTEMPT_REF, digest)[0], command)
            print('ARCHIVE_OUTPUT=' + json.dumps(result, sort_keys=True))

class ArchiveCliTests(unittest.TestCase):
    def test_product_entry_parses_literal_selection_and_renders_native_archive(self):
        import contextlib
        import io
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider import journal_archive
        from magnet_provider.terminal_outbox import TerminalOutbox
        from magnet_provider_products.default import command as product_command
        with tempfile.TemporaryDirectory() as temporary:
            store = TerminalOutbox(Path(temporary) / 'terminal', binding='https://api.example|provider:one')
            self.addCleanup(store.close)
            command = fixture._complete_command()
            store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
            store.bind_job(fixture.PROVIDER_ATTEMPT_KEY, JOB)
            store.hold(fixture.PROVIDER_ATTEMPT_KEY)
            digest = store.record_digest(fixture.PROVIDER_ATTEMPT_KEY)
            async def run(product, args):
                self.assertEqual(args.reason, 'Investigated $literal; work retained.')
                self.assertEqual(args.maximum_shutdown_drain_seconds, 241)
                def response(request):
                    body = canonical_json_bytes({'schema_id': 'nmr.provider.execution_attempt_read_response.v1',
                        'execution_attempt_ref': command.execution_attempt_ref, 'job_ref': JOB,
                        'state': 'expired', 'job_state': 'closed'})
                    return httpx.Response(200, headers={'content-type': 'application/json'}, stream=http_fixture._BytesStream((body,)), request=request)
                async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
                    return await journal_archive.archive_closed(store, http_fixture._client(transport),
                        args.provider_attempt_key, args.execution_attempt_ref, args.record_digest, args.reason)
            output = io.StringIO()
            argv = ['magnet-provider-product', 'journal-archive-closed', '--provider-attempt-key=' + fixture.PROVIDER_ATTEMPT_KEY,
                '--execution-attempt-ref=' + command.execution_attempt_ref, '--record-digest=' + digest,
                '--reason=Investigated $literal; work retained.', '--maximum-shutdown-drain-seconds=241']
            with patch.object(product_command.sys, 'argv', argv), patch.object(journal_archive, '_run', side_effect=run), contextlib.redirect_stdout(output):
                self.assertEqual(product_command.main(), 0)
            document = json.loads(output.getvalue())
            self.assertEqual(document['delivery'], 'unconfirmed')
            self.assertEqual(store.records(), ())
            print('ARCHIVE_CLI_OUTPUT=' + output.getvalue().strip())

    def test_cli_failure_emits_bounded_closed_operator_handoff(self):
        import contextlib
        import io
        from unittest.mock import patch
        from magnet_provider import journal_archive
        from magnet_provider.inspection_document import parse_inspection_document
        output = io.StringIO()
        argv = ['--provider-attempt-key=key', '--execution-attempt-ref=attempt',
            '--record-digest=digest', '--reason=Investigated.', '--maximum-shutdown-drain-seconds=241']
        with patch.object(journal_archive, '_run', side_effect=TerminalOutboxError('Selected record digest changed.')), contextlib.redirect_stdout(output):
            self.assertEqual(journal_archive.main(None, argv), 2)
        document = parse_inspection_document(output.getvalue().encode(), failure=True)
        self.assertEqual(document['error'], 'Selected record digest changed.')
        self.assertEqual(document['archive_state'], 'unconfirmed')
        self.assertIn('inspect', document['next_action'])
        print('ARCHIVE_FAILURE_OUTPUT=' + output.getvalue().strip())

class ArchiveReadExplanationTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_cause_and_unavailable_read_explain_different_operator_conditions(self):
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.journal_archive import archive_closed
        messages = []
        for status in (403, 503):
            store = Mock()
            store.archive_selection.return_value = (fixture._complete_command(), JOB, {})
            async def response(request):
                return http_fixture._problem_response(status) if status == 403 else http_fixture._unavailable_response(status)
            async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
                with self.assertRaises(ValueError) as caught:
                    await archive_closed(store, http_fixture._client(transport), fixture.PROVIDER_ATTEMPT_KEY,
                        fixture.EXECUTION_ATTEMPT_REF, DIGEST, 'Investigated.')
            messages.append(str(caught.exception))
            store.archive_closed.assert_not_called()
        self.assertIn('authorization_denied', messages[0])
        self.assertIn('request:test', messages[0])
        self.assertIn('permissions', messages[0])
        self.assertIn('verified', messages[0])
        self.assertIn('unavailable', messages[1])
        self.assertNotEqual(messages[0], messages[1])
        print('ARCHIVE_READ_FAILURES=' + json.dumps(messages))

    async def test_same_status_causes_and_unverified_evidence_keep_distinct_meanings(self):
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.journal_archive import archive_closed
        for code, verified in (('signature_expired', True), ('authentication_window_closed', True), ('signature_expired', False)):
            store = Mock()
            store.archive_selection.return_value = (fixture._complete_command(), JOB, {})
            async def response(request):
                return http_fixture._problem_response(401, request_id_header='request:test' if verified else 'request:other',
                    document_updates={'code': code})
            async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
                with self.assertRaises(ValueError) as caught:
                    await archive_closed(store, http_fixture._client(transport), fixture.PROVIDER_ATTEMPT_KEY,
                        fixture.EXECUTION_ATTEMPT_REF, DIGEST, 'Investigated.')
            message = str(caught.exception)
            self.assertIn(code, message)
            self.assertIn('verified API cause' if verified else 'unverified response evidence', message)
            if not verified:
                self.assertNotIn('Every retry uses', message)
            store.archive_closed.assert_not_called()
            print('ARCHIVE_SAME_STATUS_OUTPUT=' + message)


class ArchiveStartupPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_consumes_explicit_deployment_drain_limit(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from magnet_provider import journal_archive
        args = SimpleNamespace(reason='Investigated.', maximum_shutdown_drain_seconds=241)
        with patch.object(journal_archive, '_load_startup_inputs', side_effect=ValueError('stop before resources')) as load:
            with self.assertRaisesRegex(ValueError, 'stop before resources'):
                await journal_archive._run(None, args)
        self.assertEqual(load.call_args.kwargs['maximum_shutdown_drain_seconds'], 241)
