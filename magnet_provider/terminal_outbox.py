"""Provider-owned exact terminal obligations, independent of API interpretation."""
from __future__ import annotations

from functools import wraps
from dataclasses import asdict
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
from magnet_provider._nmr_api_failures import FailureInterpretation, interpret_problem
from magnet_provider.canonical_json import canonical_json_bytes

from magnet_provider.attempt_outcome import (
    PreparedAttemptComplete, PreparedAttemptFail,
    restore_attempt_complete, restore_attempt_fail,
    parse_attempt_complete_response, parse_attempt_fail_response,
)


class TerminalOutboxError(RuntimeError):
    """Storage cannot safely authorize another terminal effect."""


class TerminalOutboxIntegrityError(TerminalOutboxError):
    """Retained evidence cannot safely authorize effects or retirement."""


def _storage_boundary(operation):
    @wraps(operation)
    def guarded(self, *args, **kwargs):
        if getattr(self, "_poisoned", False):
            raise TerminalOutboxError("Terminal outbox durability is unresolved; restart after restoring storage")
        try:
            return operation(self, *args, **kwargs)
        except (sqlite3.Error, OSError, ValueError, TypeError, TerminalOutboxIntegrityError) as error:
            self._poisoned = True
            raise TerminalOutboxError(
                f"Cannot {operation.__name__} terminal outbox ({type(error).__name__}); "
                "no further sends are authorized by this owner. Restore storage and restart; "
                "do not delete retained commands."
            ) from error
    return guarded


class TerminalOutbox:
    @_storage_boundary
    def __init__(self, directory: Path, *, binding: str):
        self.directory = directory
        self._reservations: set[str] = set()
        self._lock = self._db = None
        try:
            directory.mkdir(mode=0o700, parents=False, exist_ok=True)
            status = directory.lstat()
            if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
                raise TerminalOutboxError("Terminal outbox must be a private provider-owned directory")
            self._lock = os.open(directory / "owner.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            database = directory / "terminal.sqlite3"
            if database.exists() or database.is_symlink():
                metadata = database.lstat()
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                    raise TerminalOutboxError("Terminal outbox database ownership is invalid")
            descriptor = os.open(database, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            os.close(descriptor)
            self._db = sqlite3.connect(database)
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA journal_mode=DELETE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1}:
                raise TerminalOutboxError("Terminal outbox version is unsupported")
            with self._db:
                self._db.execute("PRAGMA user_version=1")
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
        for key, kind, body, digest, state, receipt, uncertain, sending, problem, job_ref, snapshot in self._db.execute("SELECT key, kind, body, digest, state, receipt, uncertain, sending, problem, job_ref, snapshot FROM terminal"):
            _require_attempt_key(key)
            if kind not in {"complete", "fail"} or state not in {"pending", "held", "reconciling", "confirmed"} or sha256(body).hexdigest() != digest:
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
            else:
                result.append((key, command, state))
        return tuple(result)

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
    def hold(self, key, *, stop_read_recovery=False):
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
        prior = self.prior_uncertainty(key)
        with self._db:
            self._db.execute("UPDATE terminal SET uncertain=?, sending=1 WHERE key=? AND state='pending'", (int(prior), key))

    @_storage_boundary
    def observe_send(self, key, outcome):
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
    def describe(self, key):
        self.records()
        kind, state, uncertain, sending, raw, snapshot = self._db.execute(
            "SELECT kind, state, uncertain, sending, problem, snapshot FROM terminal WHERE key=?", (key,)).fetchone()
        problem = self._restore_problem(raw, kind=kind)
        certainty = "an earlier or current send may have committed" if uncertain or sending else "recorded sends did not commit the change"
        behavior = {"pending": "exact replay remains pending", "reconciling": "only API state reads may resume automatically",
                    "held": "automatic resending is stopped", "confirmed": "matching receipt confirmed delivery"}[state]
        explanation = "" if snapshot is None else (
            f" Observed API Attempt state={json.loads(snapshot)['state']}; this read is not a matching terminal receipt.")
        if problem is not None:
            explanation += (f" API evidence {'verified' if problem.verified else 'unverified'}: "
                           f"code={problem.code!r}, request={problem.header_request_id!r}, body_request={problem.body_request_id!r}, "
                           f"detail={problem.detail!r}, recovery={problem.conflict_description or problem.recovery_description!r}.")
        return (f"Terminal {kind} retained for {key}; {certainty}; {behavior}. "
                "The result or report remains intact locally; this does not confirm user delivery. "
                "Provider ops must investigate held API conditions; provider developers must reconcile request mismatches without editing retained bytes."
                + explanation)


    @_storage_boundary
    def bind_job(self, key, job_ref):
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

    def __getattr__(self, name):
        return getattr(self.client, name)
