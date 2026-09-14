"""Closed held reports retain evidence and key identity after local recovery ends."""
import json
import sqlite3
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError
from magnet_provider.provider_protocol import ProviderProtocolFailure, ProviderProtocolFailureReason, ExecutionAttemptCommitCertainty
import test_terminal_delivery as fixture

KEY = fixture.PROVIDER_ATTEMPT_KEY
JOB = 'job:one'
BINDING = 'https://api.example|provider:one'


class TerminalArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'terminal'

    def open(self, **kwargs):
        store = TerminalOutbox(self.root, binding=BINDING, **kwargs)
        self.addCleanup(store.close)
        return store

    def seed(self, store, command=None):
        command = command or fixture._complete_command()
        store.retain(KEY, command)
        store.bind_job(KEY, JOB)
        store.begin_send(KEY)
        store.hold(KEY)
        return command

    def snapshot(self, command, state='expired', job=JOB):
        return canonical_json_bytes({'schema_id': 'nmr.provider.execution_attempt_read_response.v1',
            'execution_attempt_ref': command.execution_attempt_ref, 'job_ref': job,
            'state': state, 'job_state': 'closed'})

    def test_archive_preserves_original_row_and_excludes_replay_after_reopen(self):
        for factory in (fixture._complete_command, fixture._fail_command):
            with self.subTest(factory=factory), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory) / 'terminal'
                store = self.open()
                command = self.seed(store, factory())
                digest = store.record_digest(KEY)
                selected, job, original = store.archive_selection(KEY, command.execution_attempt_ref, digest)
                self.assertEqual((selected, job), (command, JOB))
                result = store.archive_closed(KEY, digest, self.snapshot(command), 'Investigated expiry.')
                self.assertEqual(result['record_digest'], digest)
                self.assertEqual(store.records(), ())
                store.close()
                reopened = self.open()
                self.assertEqual(reopened.archive_selection(KEY, command.execution_attempt_ref, digest)[2], original)
                self.assertEqual(reopened.archive_closed(KEY, digest, self.snapshot(command), 'Retry after lost response.'), result)
                with self.assertRaises(TerminalOutboxError):
                    reopened.retain(KEY, command)

    def test_whole_record_digest_changes_with_uncertainty_but_not_another_record(self):
        store = self.open()
        command = fixture._complete_command()
        store.retain(KEY, command)
        first = store.record_digest(KEY)
        store.begin_send(KEY)
        self.assertNotEqual(first, store.record_digest(KEY))
        second = store.record_digest(KEY)
        store.retain('magnet-provider.v1:'+'c'*64, fixture._fail_command())
        self.assertEqual(second, store.record_digest(KEY))

    def test_nonheld_stale_missing_job_or_wrong_snapshot_preserves_row(self):
        for condition in ('pending','stale','missing_job','live','wrong_job'):
            with self.subTest(condition=condition), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory) / 'terminal'
                store = self.open()
                command = fixture._complete_command()
                store.retain(KEY, command)
                if condition != 'missing_job': store.bind_job(KEY, JOB)
                if condition != 'pending': store.hold(KEY)
                digest = store.record_digest(KEY)
                with self.assertRaises(TerminalOutboxError):
                    if condition in ('pending','stale','missing_job'):
                        store.archive_selection(KEY, command.execution_attempt_ref, 'sha256:'+'0'*64 if condition == 'stale' else digest)
                    else:
                        store.archive_closed(KEY, digest, self.snapshot(command, state='in_progress' if condition=='live' else 'expired', job='job:other' if condition=='wrong_job' else JOB), 'Investigated.')
                store.close()
                self.assertEqual(self.open().records()[0][1].canonical_body, command.canonical_body)

    def test_archived_record_cannot_be_changed_by_stale_runtime_calls(self):
        for operation in ('begin_send','observe_send','bind_job','confirm','hold'):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                self.root = Path(directory) / 'terminal'
                store = self.open()
                command = self.seed(store)
                digest = store.record_digest(KEY)
                store.archive_closed(KEY, digest, self.snapshot(command), 'Investigated.')
                calls = {
                    'begin_send': lambda: store.begin_send(KEY),
                    'observe_send': lambda: store.observe_send(KEY, ProviderProtocolFailure(ProviderProtocolFailureReason.AUTHENTICATION_FAILED, ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED)),
                    'bind_job': lambda: store.bind_job(KEY, JOB),
                    'confirm': lambda: store.confirm(KEY, command, fixture._complete_response()),
                    'hold': lambda: store.hold(KEY),
                }
                with self.assertRaises(TerminalOutboxError): calls[operation]()
                store.close()
                self.assertEqual(self.open().records(), ())

    def test_transaction_failure_preserves_held_record_without_partial_archive(self):
        store = self.open()
        command = self.seed(store)
        digest = store.record_digest(KEY)
        store._db.execute("CREATE TRIGGER fixture_refuse_archive BEFORE UPDATE OF state ON terminal WHEN NEW.state='archived' BEGIN SELECT RAISE(ABORT, 'fixture storage failure'); END")
        with self.assertRaises(TerminalOutboxError):
            store.archive_closed(KEY, digest, self.snapshot(command), 'Investigated.')
        store.close()
        reopened = self.open()
        self.assertEqual(reopened.records()[0][2], 'held')
        self.assertEqual(reopened.record_digest(KEY), digest)
        self.assertEqual(reopened._db.execute('SELECT COUNT(*) FROM archive').fetchone()[0], 0)

    def test_legacy_readonly_and_forward_migration_preserve_exact_evidence(self):
        store = self.open()
        command = self.seed(store)
        digest = store.record_digest(KEY)
        store.close()
        database = self.root / 'terminal.sqlite3'
        with sqlite3.connect(database) as connection:
            connection.execute('DROP TABLE archive')
            connection.execute('PRAGMA user_version=1')
        original_bytes = database.read_bytes()
        reader = self.open(read_only=True)
        self.assertEqual(reader.record_digest(KEY), digest)
        reader.close()
        self.assertEqual(database.read_bytes(), original_bytes)
        migrated = self.open()
        self.assertEqual(migrated._db.execute('PRAGMA user_version').fetchone(), (2,))
        self.assertEqual(migrated.record_digest(KEY), digest)
        self.assertEqual(migrated.records()[0][1], command)

    def test_wrong_owner_cannot_migrate_the_journal(self):
        store = self.open()
        self.seed(store)
        store.close()
        database = self.root / 'terminal.sqlite3'
        with sqlite3.connect(database) as connection:
            connection.execute('DROP TABLE archive')
            connection.execute('PRAGMA user_version=1')
        before = database.read_bytes()
        with self.assertRaises(TerminalOutboxError):
            TerminalOutbox(self.root, binding='other-origin|other-provider')
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(sqlite3.connect(database).execute('PRAGMA user_version').fetchone(), (1,))

    def test_lost_commit_confirmation_is_uncertain_and_reopens_complete_archive(self):
        store = self.open()
        command = self.seed(store)
        digest = store.record_digest(KEY)
        connection = store._db
        class LostCommitConfirmation:
            def __getattr__(self, name): return getattr(connection, name)
            def __enter__(self): return connection.__enter__()
            def __exit__(self, *args):
                connection.__exit__(*args)
                raise sqlite3.OperationalError('Commit acknowledgement lost')
        store._db = LostCommitConfirmation()
        with self.assertRaises(TerminalOutboxError) as caught:
            store.archive_closed(KEY, digest, self.snapshot(command), 'Investigated expiry.')
        self.assertIn('unconfirmed', str(caught.exception).lower())
        self.assertIn('inspect', str(caught.exception).lower())
        store.close()
        reopened = self.open()
        self.assertEqual(reopened.records(), ())
        result = reopened.archive_closed(KEY, digest, self.snapshot(command), 'Retry after lost response.')
        self.assertEqual(result['record_digest'], digest)
        self.assertEqual(reopened._db.execute('SELECT reason FROM archive').fetchone()[0], 'Investigated expiry.')
