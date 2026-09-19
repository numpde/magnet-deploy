"""Provider-owned exact terminal obligations, independent of API interpretation."""
from __future__ import annotations

from functools import wraps
from dataclasses import asdict
from base64 import b64encode
import json
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat

from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import TerminalReportRetained
from magnet_provider.attempt_start import _require_attempt_key
from magnet_provider._nmr_api_failures import FailureInterpretation, interpret_problem, attempt_is_closed
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes

from magnet_provider.attempt_outcome import (
    PreparedAttemptComplete, PreparedAttemptFail,
    restore_attempt_complete, restore_attempt_fail,
    parse_attempt_complete_response, parse_attempt_fail_response,
)


_RECORD_COLUMNS = ("key", "kind", "body", "digest", "state", "receipt", "uncertain", "sending", "problem", "job_ref", "snapshot")


class TerminalOutboxError(RuntimeError):
    """Storage cannot safely authorize another terminal effect."""


class TerminalOutboxIntegrityError(TerminalOutboxError):
    """Retained evidence cannot safely authorize effects or retirement."""


def validate_archive_reason(reason):
    """One local admission rule for the command and durable archive writer."""
    if type(reason) is not str or not reason.strip() or not reason.isprintable() or len(reason.encode("utf-8")) > 2048:
        raise TerminalOutboxIntegrityError("Archive reason must be nonempty printable text within 2048 UTF-8 bytes")


def _storage_boundary(operation):
    @wraps(operation)
    def guarded(self, *args, **kwargs):
        if getattr(self, "_poisoned", False):
            raise TerminalOutboxError("Terminal outbox durability is unresolved; restart after restoring storage")
        if getattr(self, "_read_only", False) and operation.__name__ not in {"__init__", "records", "prior_uncertainty", "describe", "recovery_context", "inspection_facts", "recorded_owner", "record_digest"}:
            raise TerminalOutboxError("Read-only terminal inspection cannot mutate retained work")
        try:
            return operation(self, *args, **kwargs)
        except (sqlite3.Error, OSError, ValueError, TypeError, TerminalOutboxIntegrityError) as error:
            self._poisoned = True
            if operation.__name__ in {"archive_selection", "archive_closed"}:
                detail = str(error) if isinstance(error, TerminalOutboxIntegrityError) else type(error).__name__
                raise TerminalOutboxError(
                    f"Archival outcome unconfirmed while {operation.__name__}: {detail}. "
                    "Provider remains stopped; preserve the database and inspect retained work and archive "
                    "before retrying the same selection or restarting. No report was sent."
                ) from error
            raise TerminalOutboxError(
                f"Cannot {operation.__name__} terminal outbox ({type(error).__name__}); "
                "no further sends are authorized by this owner. Restore storage and restart; "
                "do not delete retained commands."
            ) from error
    return guarded


class TerminalOutbox:
    @_storage_boundary
    def __init__(self, directory: Path, *, binding: str | None = None, read_only: bool = False):
        self.directory = directory
        self._read_only = read_only
        self._reservations: set[str] = set()
        self._lock = self._db = None
        try:
            if not read_only:
                if type(binding) is not str or not binding:
                    raise TerminalOutboxError("Writable terminal outbox requires an owner binding")
                directory.mkdir(mode=0o700, parents=False, exist_ok=True)
            status = directory.lstat()
            if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
                raise TerminalOutboxError("Terminal outbox must be a private provider-owned directory")
            lock_path = directory / "owner.lock"
            if read_only:
                lock_status = lock_path.lstat()
                if not stat.S_ISREG(lock_status.st_mode) or lock_status.st_uid != os.getuid() or lock_status.st_mode & 0o077:
                    raise TerminalOutboxError("Terminal outbox lock ownership is invalid")
            self._lock = os.open(lock_path, (os.O_RDONLY if read_only else os.O_RDWR | os.O_CREAT) | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            database = directory / "terminal.sqlite3"
            if database.exists() or database.is_symlink():
                metadata = database.lstat()
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                    raise TerminalOutboxError("Terminal outbox database ownership is invalid")
            if read_only:
                if not database.exists():
                    raise TerminalOutboxError("Terminal outbox database is missing")
                if any((directory / (database.name + suffix)).exists() or
                       (directory / (database.name + suffix)).is_symlink()
                       for suffix in ("-journal", "-wal", "-shm")):
                    raise TerminalOutboxError("Terminal outbox recovery files require writable owner recovery before inspection")
                self._db = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
                self._version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if self._version not in {1, 2}:
                    raise TerminalOutboxError("Terminal outbox version requires owner migration before inspection")
                owners = self._db.execute("SELECT binding FROM owner").fetchall()
                if len(owners) != 1 or type(owners[0][0]) is not str or not owners[0][0] or len(owners[0][0]) > 8192:
                    raise TerminalOutboxError("Terminal outbox recorded ownership is invalid")
                if binding is not None and owners != [(binding,)]:
                    raise TerminalOutboxError("Terminal outbox belongs to another provider or API origin")
                self.records()
                return
            descriptor = os.open(database, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(descriptor)
            self._db = sqlite3.connect(database)
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA journal_mode=DELETE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1, 2}:
                raise TerminalOutboxError("Terminal outbox version is unsupported")
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute("CREATE TABLE IF NOT EXISTS owner (binding TEXT NOT NULL)")
                owners = self._db.execute("SELECT binding FROM owner").fetchall()
                if not owners:
                    self._db.execute("INSERT INTO owner VALUES (?)", (binding,))
                elif owners != [(binding,)]:
                    raise TerminalOutboxError("Terminal outbox belongs to another provider or API origin")
                self._db.execute("CREATE TABLE IF NOT EXISTS terminal (key TEXT PRIMARY KEY, kind TEXT NOT NULL, body BLOB NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT)")
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(terminal)")}
                for name, definition in (("uncertain", "INTEGER NOT NULL DEFAULT 1"),
                                         ("sending", "INTEGER NOT NULL DEFAULT 0"),
                                         ("problem", "TEXT"), ("job_ref", "TEXT"), ("snapshot", "BLOB")):
                    if name not in columns:
                        self._db.execute(f"ALTER TABLE terminal ADD COLUMN {name} {definition}")
                self._db.execute("CREATE TABLE IF NOT EXISTS archive (key TEXT PRIMARY KEY, original BLOB NOT NULL, snapshot BLOB NOT NULL, reason TEXT NOT NULL)")
                self._db.execute("CREATE TABLE IF NOT EXISTS terminal_phase (attempt_ref TEXT PRIMARY KEY, phase TEXT NOT NULL CHECK (phase IN ('preparing', 'running')))")
                self._db.execute("PRAGMA user_version=2")
            self._version = 2
            for target in (directory, directory.parent):
                descriptor = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            self.records()
        except BaseException:
            self.close()
            raise

    @_storage_boundary
    def recorded_owner(self):
        return self._db.execute("SELECT binding FROM owner").fetchone()[0]

    def close(self):
        try:
            if self._db is not None:
                self._db.close()
                self._db = None
        finally:
            if self._lock is not None:
                os.close(self._lock)
                self._lock = None

    @_storage_boundary
    def records(self):
        result = []
        archived_keys = set()
        for key, kind, body, digest, state, receipt, uncertain, sending, problem, job_ref, snapshot in self._db.execute("SELECT key, kind, body, digest, state, receipt, uncertain, sending, problem, job_ref, snapshot FROM terminal"):
            _require_attempt_key(key)
            if kind not in {"complete", "fail"} or state not in {"pending", "held", "reconciling", "confirmed", "archived"} or sha256(body).hexdigest() != digest:
                raise TerminalOutboxIntegrityError("Terminal outbox record failed integrity validation")
            command = (restore_attempt_complete if kind == "complete" else restore_attempt_fail)(body)
            if uncertain not in {0, 1} or sending not in {0, 1}:
                raise TerminalOutboxIntegrityError("Invalid retained delivery certainty")
            interpretation = self._restore_problem(problem, kind=kind)
            if state == "reconciling" and (interpretation is None or not interpretation.verified or interpretation.conflict_action != "reconcile_state"):
                raise TerminalOutboxIntegrityError("Read recovery requires a verified canonical constraint")
            if job_ref is not None:
                from magnet_provider.resource_ref import is_job_ref
                if not is_job_ref(job_ref):
                    raise TerminalOutboxIntegrityError("Retained Job binding is invalid")
            if snapshot is not None:
                from magnet_provider.attempt_read import parse_attempt_read_response
                parse_attempt_read_response(snapshot, expected_execution_attempt_ref=command.execution_attempt_ref,
                                            expected_job_ref=job_ref)
            if state == "confirmed":
                parser = parse_attempt_complete_response if kind == "complete" else parse_attempt_fail_response
                parser(receipt, command=command)
            elif receipt is not None:
                raise TerminalOutboxIntegrityError("Unconfirmed terminal record contains a receipt")
            elif state == "archived":
                self._validated_archive(key)
                archived_keys.add(key)
            else:
                result.append((key, command, state))
        if self._version == 2 and {row[0] for row in self._db.execute("SELECT key FROM archive")} != archived_keys:
            raise TerminalOutboxIntegrityError("Archive evidence does not match archived obligations")
        return tuple(result)

    def _record_envelope(self, key):
        columns = tuple(row[1] for row in self._db.execute("PRAGMA table_info(terminal)"))
        if columns != _RECORD_COLUMNS:
            raise TerminalOutboxIntegrityError("Unsupported terminal row representation")
        row = self._db.execute("SELECT * FROM terminal WHERE key=?", (key,)).fetchone()
        if row is None:
            raise TerminalOutboxIntegrityError("Missing retained terminal obligation")
        values = {name: {"blob_base64": b64encode(value).decode("ascii")} if type(value) is bytes else value
                  for name, value in zip(columns, row)}
        return {"schema_id": "magnet.terminal_record.v1", "owner": self.recorded_owner(), "columns": values}

    @staticmethod
    def _envelope_digest(envelope):
        return "sha256:" + sha256(canonical_json_bytes(envelope)).hexdigest()

    def _validated_archive(self, key):
        if self._version != 2:
            raise TerminalOutboxIntegrityError("Archived state requires the archival schema")
        row = self._db.execute("SELECT original, snapshot, reason FROM archive WHERE key=?", (key,)).fetchone()
        if row is None or type(row[0]) is not bytes or len(row[0]) > 4 * 1024 * 1024:
            raise TerminalOutboxIntegrityError("Missing or oversized archived original")
        original = parse_canonical_json_bytes(row[0])
        current = self._record_envelope(key)
        if current["columns"]["state"] != "archived":
            raise TerminalOutboxIntegrityError("Archive belongs to a nonarchived obligation")
        current["columns"]["state"] = "held"
        if original != current:
            raise TerminalOutboxIntegrityError("Archived original differs from retained terminal evidence")
        validate_archive_reason(row[2])
        command, job_ref = self._archive_identity(key)
        snapshot = self._closed_snapshot(row[1], command, job_ref)
        return original, snapshot

    def _archive_identity(self, key):
        from magnet_provider.resource_ref import is_job_ref
        kind, body, job_ref = self._db.execute("SELECT kind, body, job_ref FROM terminal WHERE key=?", (key,)).fetchone()
        if not is_job_ref(job_ref):
            raise TerminalOutboxIntegrityError("Archival requires the retained Job identity; keep this report held")
        command = (restore_attempt_complete if kind == "complete" else restore_attempt_fail)(body)
        return command, job_ref

    @staticmethod
    def _closed_snapshot(raw, command, job_ref):
        from magnet_provider.attempt_read import parse_attempt_read_response
        snapshot = parse_attempt_read_response(raw, expected_execution_attempt_ref=command.execution_attempt_ref, expected_job_ref=job_ref)
        if not attempt_is_closed(snapshot.attempt_state):
            raise TerminalOutboxIntegrityError("The API Attempt remains in progress; keep the report held")
        return snapshot

    @_storage_boundary
    def record_digest(self, key):
        self.records()
        envelope = self._record_envelope(key)
        if envelope["columns"]["state"] == "archived":
            envelope, _ = self._validated_archive(key)
        return self._envelope_digest(envelope)

    @_storage_boundary
    def archive_selection(self, key, expected_attempt_ref, expected_digest):
        self.records()
        envelope = self._record_envelope(key)
        if envelope["columns"]["state"] == "archived":
            envelope, _ = self._validated_archive(key)
        if envelope["columns"]["state"] != "held" or self._envelope_digest(envelope) != expected_digest:
            raise TerminalOutboxIntegrityError("Archive selection is stale or not held; inspect retained work again")
        command, job_ref = self._archive_identity(key)
        if command.execution_attempt_ref != expected_attempt_ref:
            raise TerminalOutboxIntegrityError("Archive selection names another Attempt")
        return command, job_ref, envelope

    @_storage_boundary
    def archive_closed(self, key, expected_digest, raw_snapshot, reason):
        validate_archive_reason(reason)
        self.records()
        command, job_ref = self._archive_identity(key)
        _, _, original = self.archive_selection(key, command.execution_attempt_ref, expected_digest)
        self._closed_snapshot(raw_snapshot, command, job_ref)
        with self._db:
            state = self._db.execute("SELECT state FROM terminal WHERE key=?", (key,)).fetchone()[0]
            if state == "held":
                self._db.execute("INSERT INTO archive VALUES (?, ?, ?, ?)", (key, canonical_json_bytes(original), raw_snapshot, reason))
                self._db.execute("UPDATE terminal SET state='archived' WHERE key=? AND state='held'", (key,))
        original, observed = self._validated_archive(key)
        return {"archive_key": key, "record_digest": self._envelope_digest(original),
                "execution_attempt_ref": command.execution_attempt_ref, "observed_state": observed.attempt_state,
                "archive_database": str(self.directory / "terminal.sqlite3")}

    def _reject_archived_mutation(self, key):
        row = self._db.execute("SELECT state FROM terminal WHERE key=?", (key,)).fetchone()
        if row is not None and row[0] == "archived":
            raise TerminalOutboxIntegrityError("Archived terminal evidence cannot be changed by a stale runtime call")

    def retains(self, key):
        return any(record[0] == key for record in self.records())

    @_storage_boundary
    def reserve(self, key):
        """Reserve a logical terminal slot before admitting start or computation."""
        _require_attempt_key(key)
        records = self.records()
        if key in self._reservations or any(record[0] == key for record in records):
            return
        if len(records) + len(self._reservations) >= 64:
            raise TerminalOutboxError("Terminal outbox is full; new work is stopped before start or computation")
        self._reservations.add(key)

    @_storage_boundary
    def release_reservation(self, key):
        self._reservations.discard(key)

    @_storage_boundary
    def retain(self, key, command):
        """Write ahead: any retained send may have reached the API after a crash."""
        _require_attempt_key(key)
        body = command.canonical_body
        kind = "complete" if type(command) is PreparedAttemptComplete else "fail"
        if type(command) not in {PreparedAttemptComplete, PreparedAttemptFail}:
            raise TerminalOutboxError("Invalid terminal command type")
        existing = self._db.execute("SELECT kind, body, state FROM terminal WHERE key=?", (key,)).fetchone()
        if existing is not None:
            if existing[:2] != (kind, body) or existing[2] != "pending":
                raise TerminalOutboxError("Retained terminal obligation cannot be replaced or blindly resumed")
            return
        if len(self.records()) + len(self._reservations - {key}) >= 64:
            raise TerminalOutboxError("Terminal outbox is full; resolve retained obligations before new work")
        with self._db:
            self._db.execute("INSERT INTO terminal (key, kind, body, digest, state, receipt, uncertain, sending) VALUES (?, ?, ?, ?, 'pending', NULL, 0, 0)", (key, kind, body, sha256(body).hexdigest()))
        self._reservations.discard(key)

    @_storage_boundary
    def observe_phase(self, command):
        with self._db:
            self._db.execute("INSERT INTO terminal_phase VALUES (?, ?) ON CONFLICT(attempt_ref) DO UPDATE SET phase=excluded.phase",
                (command.execution_attempt_ref, command.phase.value))

    @_storage_boundary
    def reporting_phase(self, attempt_ref):
        from magnet_provider.attempt_progress import AttemptProgressPhase
        row = self._db.execute("SELECT phase FROM terminal_phase WHERE attempt_ref=?", (attempt_ref,)).fetchone()
        return None if row is None else AttemptProgressPhase(row[0])

    @_storage_boundary
    def hold(self, key, *, stop_read_recovery=False):
        self._reject_archived_mutation(key)
        with self._db:
            self._db.execute("UPDATE terminal SET state='held' WHERE key=? AND (state='pending' OR (state='reconciling' AND ?))", (key, int(stop_read_recovery)))

    @_storage_boundary
    def confirm(self, key, command, receipt):
        existing = self._db.execute("SELECT body, state FROM terminal WHERE key=?", (key,)).fetchone()
        if existing != (command.canonical_body, "pending"):
            raise TerminalOutboxError("Receipt cannot retire a different terminal obligation")
        parser = parse_attempt_complete_response if type(command) is PreparedAttemptComplete else parse_attempt_fail_response
        parser(receipt, command=command)
        with self._db:
            self._db.execute("UPDATE terminal SET state='confirmed', receipt=?, sending=0 WHERE key=?", (receipt, key))


    @staticmethod
    def _restore_problem(raw, *, kind):
        if raw is None:
            return None
        if type(raw) is not str or len(raw.encode("utf-8")) > 32768:
            raise TerminalOutboxIntegrityError("Retained API evidence exceeds its bound")
        facts = json.loads(raw)
        result = FailureInterpretation(**facts)
        if type(result.verified) is not bool or type(result.supported) is not bool:
            raise TerminalOutboxIntegrityError("Invalid retained API evidence authority")
        if result.verified:
            body = {"type": result.problem_type, "title": result.title, "status": result.status,
                    "code": result.code, "detail": result.detail, "request_id": result.body_request_id,
                    "instance": result.instance}
            if result.upload_ref is not None:
                body["upload_ref"] = result.upload_ref
            current = interpret_problem(operation="execution_attempt_" + kind,
                status=result.status, content_type="application/problem+json",
                header_request_id=result.header_request_id, body=canonical_json_bytes(body))
            if not current.verified or current != result:
                raise TerminalOutboxIntegrityError("Retained API evidence disagrees with the canonical contract")
        elif any(getattr(result, name) is not None for name in
                 ("recovery_mode", "recovery_description", "current_send_effect", "conflict_action", "conflict_description")):
            raise TerminalOutboxIntegrityError("Unverified evidence cannot authorize recovery")
        return result

    @_storage_boundary
    def prior_uncertainty(self, key):
        self.records()
        row = self._db.execute("SELECT uncertain, sending FROM terminal WHERE key=?", (key,)).fetchone()
        if row is None:
            raise TerminalOutboxIntegrityError("Missing retained terminal obligation")
        return bool(row[0] or row[1])

    @_storage_boundary
    def begin_send(self, key):
        if self._db.execute("SELECT state FROM terminal WHERE key=?", (key,)).fetchone() != ("pending",):
            raise TerminalOutboxIntegrityError("Only a pending terminal command may begin sending")
        prior = self.prior_uncertainty(key)
        with self._db:
            self._db.execute("UPDATE terminal SET uncertain=?, sending=1 WHERE key=? AND state='pending'", (int(prior), key))

    @_storage_boundary
    def observe_send(self, key, outcome):
        self._reject_archived_mutation(key)
        # Import at the operation boundary to avoid coupling the wire carrier to storage.
        from magnet_provider.provider_protocol import (ExecutionAttemptCommitCertainty,
            ProviderProtocolFailure, ExecutionAttemptNotFound, ExecutionAttemptConflict)
        problem = getattr(outcome, "problem", None)
        prior = self._db.execute("SELECT uncertain FROM terminal WHERE key=?", (key,)).fetchone()[0]
        certainty = getattr(outcome, "commit_certainty", None)
        unchanged = certainty is ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
        if problem is not None and problem.verified:
            unchanged = problem.current_send_effect == "no_domain_change"
        uncertain = bool(prior or not unchanged)
        action = problem.conflict_action if problem is not None and problem.verified else None
        state = "reconciling" if action == "reconcile_state" else "held" if action in {"do_not_resend", "reconcile_original"} else "pending"
        if action is None and type(outcome) in {ProviderProtocolFailure, ExecutionAttemptNotFound, ExecutionAttemptConflict}:
            state = "held"
        with self._db:
            self._db.execute("UPDATE terminal SET uncertain=?, sending=0, problem=?, state=? WHERE key=?",
                (int(uncertain), None if problem is None else json.dumps(asdict(problem), sort_keys=True), state, key))
        if problem is not None:
            ProviderEventLogging.load().emit(TerminalReportRetained(description=self.describe(key)))

    @_storage_boundary
    def inspection_facts(self, key):
        records = {record[0]: record for record in self.records()}
        if key not in records:
            raise TerminalOutboxIntegrityError("Missing retained terminal obligation")
        _, command, state = records[key]
        kind, digest, uncertain, sending, raw, job_ref, snapshot = self._db.execute(
            "SELECT kind, digest, uncertain, sending, problem, job_ref, snapshot FROM terminal WHERE key=?", (key,)).fetchone()
        problem = self._restore_problem(raw, kind=kind)
        held = state == "held"
        return {"record_digest": self.record_digest(key), "provider_attempt_key": key, "execution_attempt_ref": command.execution_attempt_ref,
            "job_ref": job_ref, "operation": kind, "phase": state,
            "command_fingerprint": "sha256:" + digest, "command_byte_count": len(command.canonical_body),
            "command_retained": True, "delivery": "unconfirmed",
            "send_certainty": "may_have_committed" if uncertain or sending else "recorded_sends_did_not_commit",
            "observed_state": None if snapshot is None else json.loads(snapshot)["state"],
            "api_evidence": None if problem is None else {
                "verified": problem.verified, "code": problem.code, "detail": problem.detail,
                "status": problem.status, "problem_type": problem.problem_type, "title": problem.title,
                "current_send_effect": problem.current_send_effect, "recovery_mode": problem.recovery_mode,
                "rejection": problem.rejection,
                "request_id": problem.header_request_id, "body_request_id": problem.body_request_id,
                "recovery_action": problem.conflict_action,
                "recovery_description": problem.conflict_description or problem.recovery_description},
            "on_restart": {"automatic_reads": "retry_with_backoff" if state == "reconciling" else "stopped",
                "automatic_resends": "exact_command" if state == "pending" else "stopped",
                "new_work": "stopped_until_recovery", "next_actor": "provider_operator" if held else "provider",
                "next_action": "Investigate the retained API condition and reconcile original request evidence without changing retained bytes." if held else
                    "Resume only the retained command's permitted recovery; do not recompute its result."}}

    @_storage_boundary
    def describe(self, key):
        facts = self.inspection_facts(key)
        kind, state = facts["operation"], facts["phase"]
        certainty = "an earlier or current send may have committed" if facts["send_certainty"] == "may_have_committed" else "recorded sends did not commit the change"
        behavior = {"pending": "exact replay remains pending", "reconciling": "only API state reads may resume automatically",
                    "held": "automatic resending is stopped"}[state]
        observed = facts["observed_state"]
        explanation = "" if observed is None else (
            f" Observed API Attempt state={observed}; this read is not a matching terminal receipt.")
        problem = facts["api_evidence"]
        if problem is not None:
            explanation += (f" API evidence {'verified' if problem['verified'] else 'unverified'}: "
                           f"status={problem['status']}, type={problem['problem_type']!r}, title={problem['title']!r}, "
                           f"code={problem['code']!r}, request={problem['request_id']!r}, body_request={problem['body_request_id']!r}, "
                           f"current_send_effect={problem['current_send_effect']!r}, rejection={problem['rejection']!r}, "
                           f"detail={problem['detail']!r}, recovery={problem['recovery_description']!r}.")
        return (f"Terminal {kind} retained for {key}; {certainty}; {behavior}. "
                f"Attempt={facts['execution_attempt_ref']}; command={facts['command_fingerprint']}. "
                "The result or report remains intact locally; this does not confirm user delivery. "
                "Provider ops must investigate held API conditions; provider developers must reconcile request mismatches without editing retained bytes."
                + explanation)


    @_storage_boundary
    def bind_job(self, key, job_ref):
        self._reject_archived_mutation(key)
        from magnet_provider.resource_ref import is_job_ref
        if not is_job_ref(job_ref):
            raise TerminalOutboxIntegrityError("Invalid retained Job binding")
        current = self._db.execute("SELECT job_ref FROM terminal WHERE key=?", (key,)).fetchone()
        if current is None or current[0] not in {None, job_ref}:
            raise TerminalOutboxIntegrityError("Terminal Job binding cannot change")
        with self._db:
            self._db.execute("UPDATE terminal SET job_ref=? WHERE key=?", (job_ref, key))

    @_storage_boundary
    def recovery_context(self, key):
        self.records()
        return self._db.execute("SELECT state, job_ref FROM terminal WHERE key=?", (key,)).fetchone()

    @_storage_boundary
    def observe_snapshot(self, key, command, raw):
        from magnet_provider.attempt_read import parse_attempt_read_response
        state, job_ref = self.recovery_context(key)
        if state != "reconciling":
            raise TerminalOutboxIntegrityError("Only declared state reconciliation may record a recovery read")
        snapshot = parse_attempt_read_response(raw, expected_execution_attempt_ref=command.execution_attempt_ref,
                                              expected_job_ref=job_ref)
        with self._db:
            self._db.execute("UPDATE terminal SET snapshot=?, state='held' WHERE key=?", (raw, key))
        ProviderEventLogging.load().emit(TerminalReportRetained(
            description=self.describe(key) + f" Observed API Attempt state={snapshot.attempt_state}; this read is not a matching terminal receipt."))
        return snapshot


class DurableTerminalClient:
    """Composition attaches storage; API transport and receipt parsers stay owners."""
    def __init__(self, client, outbox: TerminalOutbox):
        self.client, self.terminal_outbox = client, outbox

    async def report_attempt_progress(self, command, /):
        self.terminal_outbox.observe_phase(command)
        return await self.client.report_attempt_progress(command)

    def __getattr__(self, name):
        return getattr(self.client, name)
