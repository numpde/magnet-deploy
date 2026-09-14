"""Stopped inspection preserves evidence and rejects ownership or storage ambiguity."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError
import test_terminal_delivery as fixture


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'terminal'

    def seed(self):
        store = TerminalOutbox(self.root, binding='https://api.example|provider:fixture')
        store.retain(fixture.PROVIDER_ATTEMPT_KEY, fixture._complete_command())
        store.close()

    def test_existing_records_inspect_without_filesystem_writes(self):
        self.seed()
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        from magnet_provider.journal_inspect import inspect_journal
        with patch('os.fsync', side_effect=AssertionError('inspection fsync')):
            document = inspect_journal(self.root)
        self.assertEqual(document['current_automation'], 'stopped')
        self.assertEqual(document['inventory_scope'], 'retained_terminal_obligations')
        self.assertEqual(document['next_actor'], 'provider_operator')
        self.assertIn('restart', document['next_action'])
        record = document['records'][0]
        self.assertEqual(record['delivery'], 'unconfirmed')
        self.assertTrue(record['command_retained'])
        self.assertEqual(record['on_restart']['automatic_resends'], 'exact_command')
        self.assertNotIn('body', record)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_main_outputs_validated_document_without_payload(self):
        import contextlib
        import io
        from magnet_provider import journal_inspect
        from magnet_provider.inspection_document import parse_inspection_document
        self.seed()
        output = io.StringIO()
        with patch.object(journal_inspect, 'Path', return_value=self.root), contextlib.redirect_stdout(output):
            self.assertEqual(journal_inspect.main([]), 0)
        document = parse_inspection_document(output.getvalue().encode())
        self.assertEqual(document['inventory_scope'], 'retained_terminal_obligations')
        print('INSPECTION_OUTPUT=' + output.getvalue().strip())

    def test_missing_busy_and_hot_storage_reject_without_repair(self):
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.root, read_only=True)
        self.assertFalse(self.root.exists())
        self.seed()
        writer = TerminalOutbox(self.root, binding='https://api.example|provider:fixture')
        try:
            with self.assertRaises(TerminalOutboxError):
                TerminalOutbox(self.root, read_only=True)
        finally:
            writer.close()
        (self.root / 'terminal.sqlite3-journal').write_bytes(b'hot evidence')
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.root, read_only=True)
        self.assertEqual((self.root / 'terminal.sqlite3-journal').read_bytes(), b'hot evidence')

    def test_read_only_owner_cannot_mutate(self):
        self.seed()
        reader = TerminalOutbox(self.root, read_only=True)
        self.addCleanup(reader.close)
        with self.assertRaises(TerminalOutboxError):
            reader.hold(fixture.PROVIDER_ATTEMPT_KEY)

    def test_unknown_payload_fields_and_non_records_reject(self):
        from magnet_provider.inspection_document import validate_inspection_document
        from magnet_provider.journal_inspect import inspect_journal
        self.seed()
        document = inspect_journal(self.root)
        document['records'][0]['body_base64'] = 'private'
        with self.assertRaises(ValueError):
            validate_inspection_document(document)
        document['records'] = [None]
        with self.assertRaises(ValueError):
            validate_inspection_document(document)

    def test_missing_lock_and_old_schema_do_not_repair(self):
        import sqlite3
        self.seed()
        (self.root / 'owner.lock').unlink()
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.root, read_only=True)
        self.assertFalse((self.root / 'owner.lock').exists())
        (self.root / 'owner.lock').touch(mode=0o600)
        with sqlite3.connect(self.root / 'terminal.sqlite3') as db:
            db.execute('PRAGMA user_version=0')
        before = (self.root / 'terminal.sqlite3').read_bytes()
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.root, read_only=True)
        self.assertEqual(before, (self.root / 'terminal.sqlite3').read_bytes())


class RecoveryInspectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_constraints_and_prior_uncertainty_survive_inspection(self):
        import httpx
        import test_provider_http as http_fixture
        from magnet_provider.journal_inspect import inspect_journal
        for code, phase, resend, reads in (
            ('execution_attempt_outcome_expired', 'held', 'stopped', 'stopped'),
            ('operation_conflict', 'reconciling', 'stopped', 'retry_with_backoff')):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / 'terminal'
                store = TerminalOutbox(root, binding='https://api.example|provider:fixture')
                command = fixture._complete_command()
                store.retain(fixture.PROVIDER_ATTEMPT_KEY, command)
                store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
                store.close()
                store = TerminalOutbox(root, binding='https://api.example|provider:fixture')
                store.begin_send(fixture.PROVIDER_ATTEMPT_KEY)
                async def response(request):
                    return http_fixture._problem_response(409, document_updates={'code': code})
                async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
                    outcome = await http_fixture._client(transport).complete_attempt(command)
                store.observe_send(fixture.PROVIDER_ATTEMPT_KEY, outcome)
                expected = store.inspection_facts(fixture.PROVIDER_ATTEMPT_KEY)
                store.close()
                record = inspect_journal(root)['records'][0]
                self.assertEqual(record, expected)
                self.assertEqual(record['phase'], phase)
                self.assertEqual(record['send_certainty'], 'may_have_committed')
                self.assertEqual(record['on_restart']['automatic_resends'], resend)
                self.assertEqual(record['on_restart']['automatic_reads'], reads)
                self.assertEqual(record['api_evidence']['code'], code)
