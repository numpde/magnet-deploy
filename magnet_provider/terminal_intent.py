"""Own the single durable terminal-delivery obligation awaiting retirement.

This store is not an Attempt journal: it retains only an exact prepared
complete/fail command from before first delivery through authoritative
retirement, including across uncertain delivery. A runtime-held lock
excludes another cooperating local runtime sharing the slot, while staged
write, rename, and directory sync establish crash-safe replay authority.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from typing import cast, Protocol, TypeAlias, TypeGuard

import magnet_provider.provider_events as _events
from magnet_provider.attempt_identity import is_bounded_provider_attempt_key
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    AttemptOutcomeError,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    restore_attempt_complete,
    restore_attempt_fail,
)
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID
from magnet_provider.resource_ref import is_job_ref, is_provider_ref


TERMINAL_INTENT_SCHEMA_ID_V1 = "magnet.provider.terminal_intent.v1"
TERMINAL_INTENT_SCHEMA_ID_V2 = "magnet.provider.terminal_intent.v2"
# Current writers always use v2. Retaining this alias avoids giving internal
# callers a second notion of which record representation is current.
TERMINAL_INTENT_SCHEMA_ID = TERMINAL_INTENT_SCHEMA_ID_V2
# A maximum-size complete command is a little over 1 MiB as canonical JSON.
# This closed envelope bound admits it without turning corruption into an
# unbounded startup read.
MAX_TERMINAL_INTENT_BYTES = 1_100_000
MAX_TERMINAL_INTENT_DIRECTORY_ENTRIES = 1_024
_RECORD_FIELDS_V1 = {
    "command",
    "job_ref",
    "provider_attempt_key",
    "provider_ref",
    "schema_id",
    "server_a_origin",
}
_RECORD_FIELDS_V2 = _RECORD_FIELDS_V1 | {"provider_http_contract_id"}

TerminalCommand: TypeAlias = PreparedAttemptComplete | PreparedAttemptFail

_TERMINAL_SLOT_NAME = re.compile(
    r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*[.]json",
    re.ASCII,
)
_MAX_TERMINAL_SLOT_NAME_CHARACTERS = 128


def is_terminal_command(
    value: object,
    /,
) -> TypeGuard[TerminalCommand]:
    """Recognize the two exact prepared commands that may be retained."""

    return type(value) in (PreparedAttemptComplete, PreparedAttemptFail)


def discover_file_terminal_intent_slots(
    directory: Path,
    /,
    *,
    excluded_names: frozenset[str],
) -> tuple[Path, ...]:
    """Discover historical terminal slots in the private state directory."""

    if not isinstance(directory, Path) or not directory.is_absolute():
        raise TerminalIntentError(operation="discover", reason="invalid_directory")
    if type(excluded_names) is not frozenset or any(
        type(name) is not str for name in excluded_names
    ):
        raise TerminalIntentError(operation="discover", reason="invalid_exclusions")
    try:
        scanner = os.scandir(directory)
    except FileNotFoundError:
        return ()
    except OSError:
        raise TerminalIntentError(
            operation="discover", reason="filesystem_unavailable"
        ) from None

    slot_names: set[str] = set()
    try:
        with scanner:
            for entry_count, entry in enumerate(scanner, start=1):
                if entry_count > MAX_TERMINAL_INTENT_DIRECTORY_ENTRIES:
                    raise TerminalIntentError(
                        operation="discover", reason="too_many_entries"
                    )
                name = entry.name
                for suffix in (".pending", ".lock"):
                    if name.endswith(suffix):
                        name = name[: -len(suffix)]
                        break
                if name in excluded_names or not name.endswith(".json"):
                    continue
                if (
                    len(name) > _MAX_TERMINAL_SLOT_NAME_CHARACTERS
                    or _TERMINAL_SLOT_NAME.fullmatch(name) is None
                    or entry.is_symlink()
                    or not entry.is_file(follow_symlinks=False)
                ):
                    raise TerminalIntentError(
                        operation="discover", reason="unsafe_entry"
                    )
                slot_names.add(name)
    except OSError:
        raise TerminalIntentError(
            operation="discover", reason="filesystem_unavailable"
        ) from None
    return tuple(directory / name for name in sorted(slot_names))


class TerminalIntentError(RuntimeError):
    """A durable terminal obligation could not be trusted or changed."""

    def __init__(self, *, operation: str, reason: str) -> None:
        self.operation = operation
        self.reason = reason
        super().__init__(f"terminal intent {operation} failed: {reason}")


class TerminalIntentUnavailable(TerminalIntentError):
    """The private store is temporarily unavailable without proven drift."""


class TerminalIntentLoadStore(Protocol):
    """Primitive capability for inspecting the durable terminal slot."""

    def load(self) -> TerminalIntent | None:
        """Recover one crash-safe command or a durably empty slot."""
        ...


class TerminalIntentRetirementStore(Protocol):
    """Primitive capability for retiring a matching durable command."""

    def clear(self, intent: TerminalIntent, /) -> None:
        """Retire only the matching durable command."""
        ...


class TerminalIntentStore(
    TerminalIntentRetirementStore,
    Protocol,
):
    """Persistence port required by a fresh selected-Job lifecycle."""

    def retain(
        self,
        *,
        provider_attempt_key: str,
        job_ref: str,
        command: TerminalCommand,
    ) -> TerminalIntent:
        """Durably retain this exact command, idempotently if already present."""
        ...


class TerminalIntentRecoveryStore(
    TerminalIntentLoadStore,
    TerminalIntentRetirementStore,
    Protocol,
):
    """Startup-recovery port: fence, load, and retire existing work."""

    def acquire_runtime_ownership(self) -> None:
        """Exclude another cooperating process using this durable slot."""
        ...


class TerminalIntentRuntimeStore(
    TerminalIntentStore,
    TerminalIntentRecoveryStore,
    Protocol,
):
    """Process-lifetime store composing live and startup capabilities."""

    def close(self) -> None: ...


def require_terminal_intent_load_store(
    value: object,
    /,
) -> TerminalIntentLoadStore:
    if not callable(getattr(value, "load", None)):
        raise TypeError("terminal intent load store port is invalid")
    return cast(TerminalIntentLoadStore, value)


def require_terminal_intent_retirement_store(
    value: object,
    /,
) -> TerminalIntentRetirementStore:
    if not callable(getattr(value, "clear", None)):
        raise TypeError("terminal intent retirement store port is invalid")
    return cast(TerminalIntentRetirementStore, value)


def require_terminal_intent_store(
    value: object,
    /,
) -> TerminalIntentStore:
    require_terminal_intent_retirement_store(value)
    if not callable(getattr(value, "retain", None)):
        raise TypeError("terminal intent store port is invalid")
    return cast(TerminalIntentStore, value)


def require_terminal_intent_recovery_store(
    value: object,
    /,
) -> TerminalIntentRecoveryStore:
    require_terminal_intent_load_store(value)
    require_terminal_intent_retirement_store(value)
    if not callable(getattr(value, "acquire_runtime_ownership", None)):
        raise TypeError("terminal intent recovery store port is invalid")
    return cast(TerminalIntentRecoveryStore, value)


def require_terminal_intent_runtime_store(
    value: object,
    /,
) -> TerminalIntentRuntimeStore:
    require_terminal_intent_store(value)
    require_terminal_intent_recovery_store(value)
    if not callable(getattr(value, "close", None)):
        raise TypeError("terminal intent runtime store port is invalid")
    return cast(TerminalIntentRuntimeStore, value)


def terminal_command_sha256(command: TerminalCommand, /) -> str:
    if not is_terminal_command(command):
        raise TerminalIntentError(
            operation="fingerprint",
            reason="invalid_command_type",
        )
    return "sha256:" + sha256(command.canonical_body).hexdigest()


@dataclass(frozen=True, slots=True)
class TerminalIntent:
    """Bind one exact terminal command to its API, HTTP contract, and provider."""

    server_a_origin: str
    provider_http_contract_id: str
    provider_ref: str
    provider_attempt_key: str
    job_ref: str
    command: TerminalCommand

    def __post_init__(self) -> None:
        if not _is_bounded_origin(self.server_a_origin):
            raise TerminalIntentError(
                operation="construct", reason="invalid_server_a_origin"
            )
        if self.provider_http_contract_id != PROVIDER_HTTP_CONTRACT_ID:
            raise TerminalIntentError(
                operation="construct",
                reason="unsupported_provider_http_contract",
            )
        if not is_provider_ref(self.provider_ref):
            raise TerminalIntentError(
                operation="construct", reason="invalid_provider_ref"
            )
        if not is_bounded_provider_attempt_key(self.provider_attempt_key):
            raise TerminalIntentError(
                operation="construct", reason="invalid_provider_attempt_key"
            )
        if not is_job_ref(self.job_ref):
            raise TerminalIntentError(operation="construct", reason="invalid_job_ref")
        if not is_terminal_command(self.command):
            raise TerminalIntentError(
                operation="construct", reason="invalid_command_type"
            )


class FileTerminalIntentStore:
    """Own one crash-safe record without mirroring Server A lifecycle state."""

    def __init__(
        self,
        path: Path,
        *,
        server_a_origin: str,
        provider_ref: str,
    ) -> None:
        if not isinstance(path, Path) or not path.is_absolute():
            raise TerminalIntentError(operation="construct", reason="invalid_path")
        if not _is_bounded_origin(server_a_origin) or not is_provider_ref(provider_ref):
            raise TerminalIntentError(
                operation="construct", reason="invalid_current_identity"
            )
        self._path = path
        self._pending_path = path.with_name(path.name + ".pending")
        self._lock_path = path.with_name(path.name + ".lock")
        self._server_a_origin = server_a_origin
        self._provider_ref = provider_ref
        self._lock_descriptor: int | None = None

    def acquire_runtime_ownership(self) -> None:
        if self._lock_descriptor is not None:
            raise TerminalIntentError(operation="claim", reason="already_claimed")
        self._require_directory("claim")
        descriptor = self._open_lock()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _close_quietly(descriptor)
            raise TerminalIntentError(
                operation="claim", reason="already_owned"
            ) from None
        except OSError:
            _close_quietly(descriptor)
            raise TerminalIntentUnavailable(
                operation="claim", reason="filesystem_unavailable"
            ) from None
        self._lock_descriptor = descriptor

    def close(self) -> None:
        """Release runtime ownership without altering any retained command."""

        descriptor, self._lock_descriptor = self._lock_descriptor, None
        if descriptor is None:
            return
        try:
            os.close(descriptor)
        except OSError:
            raise TerminalIntentUnavailable(
                operation="close", reason="filesystem_unavailable"
            ) from None

    def load(self) -> TerminalIntent | None:
        self._require_runtime_owner("load")
        # One store inspection is one operator observation. Reuse its policy
        # snapshot if repair emits an event instead of loading at the event site.
        event_logging = ProviderEventLogging.load()
        raw, pending = self._read_slots("load")
        if raw is not None and pending is not None:
            raise TerminalIntentError(operation="load", reason="ambiguous_records")
        if pending is not None:
            try:
                intent = self._decode_current(pending, operation="load")
            except TerminalIntentError as error:
                if error.reason != "invalid_record_syntax":
                    raise
                # No valid command can be recovered from these bytes. Because
                # they remain staging, retain() never authorized delivery.
                self._discard_incomplete_pending()
                event_logging.emit(
                    _events.TerminalIntentIncompletePendingDiscarded()
                )
                return None
            try:
                os.replace(self._pending_path, self._path)
                self._sync_directory("load")
            except OSError:
                raise TerminalIntentUnavailable(
                    operation="load", reason="filesystem_unavailable"
                ) from None
            return intent
        if raw is None:
            # Absence may be the visible result of an unlink whose directory
            # sync failed. Stabilize that state before admitting new work; a
            # later crash must not resurrect a retired command.
            self._sync_directory("load")
            return None
        intent = self._decode_current(raw, operation="load")
        # Visibility after rename is weaker than crash durability. Every
        # runtime load re-establishes the parent-directory boundary before the
        # process may treat this record as replay authority.
        self._sync_directory("load")
        return intent

    def retain(
        self,
        *,
        provider_attempt_key: str,
        job_ref: str,
        command: TerminalCommand,
    ) -> TerminalIntent:
        self._require_runtime_owner("retain")
        intent = TerminalIntent(
            server_a_origin=self._server_a_origin,
            provider_http_contract_id=PROVIDER_HTTP_CONTRACT_ID,
            provider_ref=self._provider_ref,
            provider_attempt_key=provider_attempt_key,
            job_ref=job_ref,
            command=command,
        )
        encoded = _encode_intent(intent)
        if len(encoded) > MAX_TERMINAL_INTENT_BYTES:
            raise TerminalIntentError(operation="retain", reason="record_too_large")
        existing = self.load()
        if existing is not None:
            if existing == intent:
                return intent
            raise TerminalIntentError(operation="retain", reason="slot_occupied")

        descriptor = -1
        try:
            descriptor = os.open(
                self._pending_path,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_CLOEXEC
                | os.O_NOFOLLOW,
                0o600,
            )
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as file:
                descriptor = -1
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
            os.replace(self._pending_path, self._path)
            self._sync_directory("retain")
        except FileExistsError:
            raise TerminalIntentError(
                operation="retain", reason="pending_record_exists"
            ) from None
        except OSError:
            # Best-effort cleanup makes a transient pre-fsync write retryable.
            # If cleanup fails, the visible pending record forces the next load
            # to validate or reject it instead of silently admitting new work.
            try:
                os.unlink(self._pending_path)
                self._sync_directory("retain")
            except FileNotFoundError:
                pass
            except (OSError, TerminalIntentUnavailable):
                # A later load converges whichever pending/absent state became
                # visible; the caller must retry rather than guess here.
                raise TerminalIntentUnavailable(
                    operation="retain", reason="incomplete_record"
                ) from None
            raise TerminalIntentUnavailable(
                operation="retain", reason="filesystem_unavailable"
            ) from None
        finally:
            if descriptor >= 0:
                _close_quietly(descriptor)
        return intent

    def clear(self, intent: TerminalIntent, /) -> None:
        self._require_runtime_owner("clear")
        if type(intent) is not TerminalIntent:
            raise TerminalIntentError(operation="clear", reason="intent_type")
        existing = self.load()
        if existing is None:
            # Runtime load already made the empty-slot state crash-durable.
            return
        if existing != intent:
            raise TerminalIntentError(operation="clear", reason="record_mismatch")
        try:
            os.unlink(self._path)
            self._sync_directory("clear")
        except OSError:
            raise TerminalIntentUnavailable(
                operation="clear", reason="filesystem_unavailable"
            ) from None

    def _decode_current(self, raw: bytes, *, operation: str) -> TerminalIntent:
        intent = _decode_intent(raw, operation=operation)
        if intent.server_a_origin != self._server_a_origin:
            raise TerminalIntentError(
                operation=operation, reason="server_a_origin_mismatch"
            )
        if intent.provider_ref != self._provider_ref:
            raise TerminalIntentError(
                operation=operation, reason="provider_ref_mismatch"
            )
        return intent

    def _open_lock(self) -> int:
        created = False
        try:
            descriptor = os.open(
                self._lock_path,
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | os.O_CLOEXEC
                | os.O_NOFOLLOW,
                0o600,
            )
            created = True
        except FileExistsError:
            try:
                descriptor = os.open(
                    self._lock_path,
                    os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
                )
            except OSError as error:
                if error.errno in {
                    errno.EACCES,
                    errno.EISDIR,
                    errno.ELOOP,
                    errno.EPERM,
                }:
                    raise TerminalIntentError(
                        operation="claim", reason="unsafe_lock"
                    ) from None
                raise TerminalIntentUnavailable(
                    operation="claim", reason="filesystem_unavailable"
                ) from None
        except OSError:
            raise TerminalIntentUnavailable(
                operation="claim", reason="filesystem_unavailable"
            ) from None
        try:
            if created:
                os.fchmod(descriptor, 0o600)
            lock_stat = os.fstat(descriptor)
        except OSError:
            _close_quietly(descriptor)
            raise TerminalIntentUnavailable(
                operation="claim", reason="filesystem_unavailable"
            ) from None
        if not _is_private_regular_file(lock_stat):
            _close_quietly(descriptor)
            raise TerminalIntentError(operation="claim", reason="unsafe_lock")
        return descriptor

    def _read_record(
        self,
        path: Path,
        *,
        operation: str,
        ensure_durable: bool,
    ) -> bytes | None:
        self._require_directory(operation)
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            )
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno in {errno.EACCES, errno.ELOOP, errno.EPERM}:
                raise TerminalIntentError(
                    operation=operation, reason="unsafe_record"
                ) from None
            raise TerminalIntentUnavailable(
                operation=operation, reason="record_unreadable"
            ) from None
        try:
            if not _is_private_regular_file(os.fstat(descriptor)):
                raise TerminalIntentError(
                    operation=operation, reason="unsafe_record"
                )
            with os.fdopen(descriptor, "rb") as file:
                descriptor = -1
                raw = file.read(MAX_TERMINAL_INTENT_BYTES + 1)
                if len(raw) > MAX_TERMINAL_INTENT_BYTES:
                    raise TerminalIntentError(
                        operation=operation, reason="record_too_large"
                    )
                if ensure_durable:
                    try:
                        os.fsync(file.fileno())
                    except OSError:
                        raise TerminalIntentUnavailable(
                            operation=operation, reason="pending_sync_failed"
                        ) from None
        except TerminalIntentError:
            raise
        except OSError:
            raise TerminalIntentUnavailable(
                operation=operation, reason="record_unreadable"
            ) from None
        finally:
            if descriptor >= 0:
                _close_quietly(descriptor)
        return raw

    def _read_slots(self, operation: str) -> tuple[bytes | None, bytes | None]:
        raw = self._read_record(
            self._path,
            operation=operation,
            ensure_durable=False,
        )
        pending = self._read_record(
            self._pending_path,
            operation=operation,
            # Only a sole staging record can be promoted. Fsyncing it on the
            # same safe descriptor makes complete bytes durable before decode;
            # invalid bytes are still harmless to discard afterward.
            ensure_durable=raw is None,
        )
        return raw, pending

    def _discard_incomplete_pending(self) -> None:
        try:
            os.unlink(self._pending_path)
            # Do not admit new work until the disappearance is crash-durable.
            self._sync_directory("load")
        except (OSError, TerminalIntentUnavailable):
            # Retrying load safely observes either the pending file or its
            # absence and stabilizes that visible state before continuing.
            raise TerminalIntentUnavailable(
                operation="load",
                reason="incomplete_pending_discard_unconfirmed",
            ) from None

    def _require_directory(self, operation: str) -> None:
        """Require a private owned directory for safe name-based replacement."""

        try:
            directory_stat = os.stat(self._path.parent, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            raise TerminalIntentError(
                operation=operation, reason="directory_unavailable"
            ) from None
        except OSError:
            raise TerminalIntentUnavailable(
                operation=operation, reason="filesystem_unavailable"
            ) from None
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or stat.S_IMODE(directory_stat.st_mode) != 0o700
            or directory_stat.st_uid != os.geteuid()
        ):
            raise TerminalIntentError(
                operation=operation, reason="unsafe_directory"
            )

    def _require_runtime_owner(self, operation: str) -> None:
        if self._lock_descriptor is None:
            raise TerminalIntentError(
                operation=operation, reason="runtime_owner_required"
            )

    def _sync_directory(self, operation: str) -> None:
        try:
            descriptor = os.open(
                self._path.parent,
                os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY,
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            raise TerminalIntentUnavailable(
                operation=operation, reason="directory_sync_failed"
            ) from None


def _encode_intent(intent: TerminalIntent) -> bytes:
    command = parse_canonical_json_bytes(intent.command.canonical_body)
    return canonical_json_bytes(
        {
            "command": command,
            "job_ref": intent.job_ref,
            "provider_attempt_key": intent.provider_attempt_key,
            "provider_http_contract_id": intent.provider_http_contract_id,
            "provider_ref": intent.provider_ref,
            "schema_id": TERMINAL_INTENT_SCHEMA_ID_V2,
            "server_a_origin": intent.server_a_origin,
        }
    )


def _decode_intent(raw: bytes, *, operation: str) -> TerminalIntent:
    if type(raw) is not bytes:
        raise TerminalIntentError(operation=operation, reason="record_type")
    try:
        document = parse_canonical_json_bytes(raw)
    except CanonicalJsonDecodeError as error:
        reason = (
            "invalid_record_syntax"
            if error.reason in {"invalid_json", "invalid_utf8"}
            else "invalid_record_json"
        )
        raise TerminalIntentError(operation=operation, reason=reason) from None
    if type(document) is not dict:
        raise TerminalIntentError(operation=operation, reason="invalid_record_shape")

    schema_id = document.get("schema_id")
    if schema_id == TERMINAL_INTENT_SCHEMA_ID_V1:
        if set(document) != _RECORD_FIELDS_V1:
            raise TerminalIntentError(
                operation=operation, reason="invalid_record_shape"
            )
        provider_http_contract_id = PROVIDER_HTTP_CONTRACT_ID
    elif schema_id == TERMINAL_INTENT_SCHEMA_ID_V2:
        if set(document) != _RECORD_FIELDS_V2:
            raise TerminalIntentError(
                operation=operation, reason="invalid_record_shape"
            )
        provider_http_contract_id = document["provider_http_contract_id"]
    else:
        raise TerminalIntentError(
            operation=operation, reason="wrong_record_schema_id"
        )

    command_document = document["command"]
    if type(command_document) is not dict:
        raise TerminalIntentError(
            operation=operation, reason="invalid_terminal_command"
        )
    canonical_body = canonical_json_bytes(command_document)
    try:
        match command_document.get("schema_id"):
            case value if value == ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID:
                command = restore_attempt_complete(canonical_body)
            case value if value == ATTEMPT_FAIL_REQUEST_SCHEMA_ID:
                command = restore_attempt_fail(canonical_body)
            case _:
                raise TerminalIntentError(
                    operation=operation, reason="unknown_terminal_command"
                )
    except AttemptOutcomeError:
        raise TerminalIntentError(
            operation=operation, reason="invalid_terminal_command"
        ) from None
    try:
        return TerminalIntent(
            server_a_origin=document["server_a_origin"],
            provider_http_contract_id=provider_http_contract_id,
            provider_ref=document["provider_ref"],
            provider_attempt_key=document["provider_attempt_key"],
            job_ref=document["job_ref"],
            command=command,
        )
    except TerminalIntentError as error:
        if error.reason == "unsupported_provider_http_contract":
            raise TerminalIntentError(
                operation=operation,
                reason="unsupported_provider_http_contract",
            ) from None
        raise TerminalIntentError(
            operation=operation, reason="invalid_record_values"
        ) from None


def _is_private_regular_file(value: os.stat_result) -> bool:
    return (
        stat.S_ISREG(value.st_mode)
        and stat.S_IMODE(value.st_mode) == 0o600
        and value.st_uid == os.geteuid()
        and value.st_nlink == 1
    )


def _close_quietly(descriptor: int) -> None:
    """Do not let secondary descriptor cleanup replace the primary I/O fact."""

    try:
        os.close(descriptor)
    except OSError:
        pass


def _is_bounded_origin(value: object) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 2_048
        and all(0x21 <= ord(character) <= 0x7E for character in value)
    )
