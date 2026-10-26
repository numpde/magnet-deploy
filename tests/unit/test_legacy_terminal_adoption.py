import fcntl
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest

from magnet_provider.attempt_outcome import prepare_attempt_fail
from magnet_provider.canonical_json import canonical_json_bytes

from magnet_provider.legacy_terminal_adoption import (
    LegacyTerminalAdoptionRefused,
    require_legacy_terminal_adoption,
)


BINDING = "https://api.example.test|provider:fixture"
KEY = "magnet-provider.v1:" + "a" * 64
ATTEMPT = "execution_attempt:sha256:" + "2" * 64


class LegacyTerminalAdoptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def initialize(self, *, state=None, sending=0, uncertain=0, owner=BINDING):
        (self.directory / "owner.lock").touch(mode=0o600)
        database = self.directory / "terminal.sqlite3"
        with sqlite3.connect(database) as connection:
            # Exact table/column definitions from the deployed outbox owner
            # at d7a5956; a lookalike fixture once hid an archive-name mismatch.
            connection.executescript(
                "PRAGMA user_version=2;"
                "CREATE TABLE owner (binding TEXT NOT NULL);"
                "CREATE TABLE terminal (key TEXT PRIMARY KEY, kind TEXT NOT NULL, body BLOB NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT);"
                "ALTER TABLE terminal ADD COLUMN uncertain INTEGER NOT NULL DEFAULT 1;"
                "ALTER TABLE terminal ADD COLUMN sending INTEGER NOT NULL DEFAULT 0;"
                "ALTER TABLE terminal ADD COLUMN problem TEXT;"
                "ALTER TABLE terminal ADD COLUMN job_ref TEXT;"
                "ALTER TABLE terminal ADD COLUMN snapshot BLOB;"
                "CREATE TABLE archive (key TEXT PRIMARY KEY, original BLOB NOT NULL, snapshot BLOB NOT NULL, reason TEXT NOT NULL);"
                "CREATE TABLE terminal_phase (attempt_ref TEXT PRIMARY KEY, phase TEXT NOT NULL CHECK (phase IN ('preparing', 'running')));"
            )
            connection.execute("INSERT INTO owner VALUES (?)", (owner,))
            if state is not None:
                command = prepare_attempt_fail(
                    execution_attempt_ref=ATTEMPT,
                    failure_code="provider_execution_interrupted",
                    failure_message="Synthetic interrupted fixture.",
                )
                receipt = canonical_json_bytes({
                    "schema_id": "nmr.provider.execution_attempt_fail_response.v1",
                    "execution_attempt_ref": ATTEMPT,
                    "failure_code": command.failure_code,
                    "failure_message": command.failure_message,
                    "committed_at": "2026-10-26T00:00:00Z",
                    "replayed": False,
                }) if state == "confirmed" else None
                columns = {
                    "key": KEY, "kind": "fail", "body": command.canonical_body,
                    "digest": sha256(command.canonical_body).hexdigest(), "state": state,
                    "receipt": receipt, "uncertain": uncertain, "sending": sending,
                    "problem": None, "job_ref": "job:fixture", "snapshot": None,
                }
                connection.execute(
                    "INSERT INTO terminal VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(columns.values()),
                )
            if state == "archived":
                columns["state"] = "held"
                envelope = canonical_json_bytes({
                    "schema_id": "magnet.terminal_record.v1", "owner": owner,
                    "columns": {name: {"blob_base64": b64encode(value).decode()} if type(value) is bytes else value for name, value in columns.items()},
                })
                snapshot = canonical_json_bytes({
                    "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                    "execution_attempt_ref": ATTEMPT, "job_ref": "job:fixture",
                    "state": "expired", "job_state": "closed",
                })
                connection.execute("INSERT INTO archive VALUES (?, ?, ?, ?)", (KEY, envelope, snapshot, "Synthetic fixture closed."))
        database.chmod(0o600)
        return database

    def test_new_directory_and_initialized_empty_store_allow_adoption(self):
        require_legacy_terminal_adoption(self.directory, BINDING)
        self.initialize()
        require_legacy_terminal_adoption(self.directory, BINDING)

    def test_pending_held_and_reconciling_refuse_without_modifying_database(self):
        for state in ("pending", "held", "reconciling"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                database = self.initialize(state=state)
                original = database.read_bytes()
                with self.assertRaises(LegacyTerminalAdoptionRefused) as raised:
                    require_legacy_terminal_adoption(self.directory, BINDING)
                self.assertIn("1 unresolved", str(raised.exception))
                self.assertEqual(database.read_bytes(), original)

    def test_confirmed_history_resolves_earlier_transport_uncertainty(self):
        database = self.initialize(state="confirmed", uncertain=1)
        original = database.read_bytes()
        require_legacy_terminal_adoption(self.directory, BINDING)
        self.assertEqual(database.read_bytes(), original)

    def test_archived_history_allows_adoption(self):
        self.initialize(state="archived", sending=1, uncertain=1)
        require_legacy_terminal_adoption(self.directory, BINDING)

    def test_unmatched_archive_key_and_nonprivate_empty_root_refuse(self):
        self.directory.chmod(0o755)
        with self.assertRaises(LegacyTerminalAdoptionRefused):
            require_legacy_terminal_adoption(self.directory, BINDING)
        self.directory.chmod(0o700)
        database = self.initialize(state="archived")
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE archive SET key=NULL")
        with self.assertRaises(LegacyTerminalAdoptionRefused):
            require_legacy_terminal_adoption(self.directory, BINDING)

    def test_recovery_files_or_live_owner_refuse(self):
        self.initialize()
        sidecar = self.directory / "terminal.sqlite3-journal"
        sidecar.touch(mode=0o600)
        with self.assertRaises(LegacyTerminalAdoptionRefused):
            require_legacy_terminal_adoption(self.directory, BINDING)
        sidecar.unlink()
        with (self.directory / "owner.lock").open("rb") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(LegacyTerminalAdoptionRefused) as raised:
                require_legacy_terminal_adoption(self.directory, BINDING)
            self.assertIsNotNone(raised.exception.__cause__)

    def test_foreign_binding_or_malformed_database_refuses_without_payload_disclosure(self):
        database = self.initialize(owner="other")
        with self.assertRaises(LegacyTerminalAdoptionRefused):
            require_legacy_terminal_adoption(self.directory, BINDING)
        database.write_bytes(b"private-corrupt-database")
        with self.assertRaises(LegacyTerminalAdoptionRefused) as raised:
            require_legacy_terminal_adoption(self.directory, BINDING)
        self.assertIsNotNone(raised.exception.__cause__)
        self.assertNotIn("private-corrupt-database", str(raised.exception))
