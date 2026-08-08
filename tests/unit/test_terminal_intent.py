"""Prove crash-safe one-slot retention without substituting for API state."""

from __future__ import annotations

import os
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from magnet_provider.attempt_outcome import (
    MAX_CANONICAL_RESULT_BYTES,
    MAX_RESULT_SCHEMA_ID_CHARS,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    MAX_TERMINAL_INTENT_BYTES,
    TerminalIntentError,
    TerminalIntentUnavailable,
    discover_file_terminal_intent_slots,
    require_terminal_intent_load_store,
    require_terminal_intent_recovery_store,
    require_terminal_intent_retirement_store,
    require_terminal_intent_runtime_store,
    require_terminal_intent_store,
    terminal_command_sha256,
)
from magnet_provider.resource_ref import MAX_JOB_REF_CHARS, MAX_PROVIDER_REF_CHARS


PROVIDER_REF = "provider:nmr-core"
ORIGIN = "https://api.example.test"
ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64
JOB_REF = "job:one"
_RUNTIME_STORE_PORTS = (
    "retain",
    "clear",
    "acquire_runtime_ownership",
    "load",
    "close",
)


class TerminalIntentPortTests(unittest.TestCase):
    def test_each_capability_accepts_exact_object_without_invoking_ports(self) -> None:
        ports = {name: Mock() for name in _RUNTIME_STORE_PORTS}
        store = SimpleNamespace(**ports)

        for validator in (
            require_terminal_intent_load_store,
            require_terminal_intent_retirement_store,
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(validator=validator.__name__):
                self.assertIs(validator(store), store)
        for port in ports.values():
            port.assert_not_called()

    def test_each_validator_rejects_each_missing_or_noncallable_required_port(self) -> None:
        requirements = (
            (require_terminal_intent_load_store, ("load",)),
            (require_terminal_intent_retirement_store, ("clear",)),
            (require_terminal_intent_store, ("retain", "clear")),
            (
                require_terminal_intent_recovery_store,
                ("acquire_runtime_ownership", "load", "clear"),
            ),
            (require_terminal_intent_runtime_store, _RUNTIME_STORE_PORTS),
        )
        for validator, required_ports in requirements:
            for port in required_ports:
                for invalid in (None, object()):
                    with self.subTest(
                        validator=validator.__name__, port=port, invalid=invalid
                    ):
                        values = {name: Mock() for name in _RUNTIME_STORE_PORTS}
                        if invalid is None:
                            del values[port]
                        else:
                            values[port] = invalid
                        with self.assertRaises(TypeError):
                            validator(SimpleNamespace(**values))

    def test_capabilities_are_independently_reusable(self) -> None:
        load_only = SimpleNamespace(load=Mock())
        retirement_only = SimpleNamespace(clear=Mock())
        live = SimpleNamespace(retain=Mock(), clear=Mock())
        recovery = SimpleNamespace(
            acquire_runtime_ownership=Mock(),
            load=Mock(),
            clear=Mock(),
        )

        self.assertIs(require_terminal_intent_load_store(load_only), load_only)
        for validator in (
            require_terminal_intent_retirement_store,
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(store="load_only", validator=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(load_only)

        self.assertIs(
            require_terminal_intent_retirement_store(retirement_only),
            retirement_only,
        )
        for validator in (
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(store="retirement_only", validator=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(retirement_only)

        self.assertIs(require_terminal_intent_store(live), live)
        for validator in (
            require_terminal_intent_load_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(store="live", validator=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(live)

        self.assertIs(require_terminal_intent_recovery_store(recovery), recovery)
        self.assertFalse(hasattr(recovery, "retain"))
        for validator in (
            require_terminal_intent_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(store="recovery", validator=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(recovery)

    def test_terminal_command_fingerprint_is_exact_and_nonmutating(self) -> None:
        commands = (
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="provider.result.v1",
                canonical_result=b'{"result":"opaque"}',
            ),
            prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="model_output_invalid",
                failure_message="The model output could not be used.",
            ),
        )
        for command in commands:
            with self.subTest(command=type(command).__name__):
                before = command.canonical_body
                self.assertEqual(
                    terminal_command_sha256(command),
                    "sha256:" + sha256(before).hexdigest(),
                )
                self.assertIs(command.canonical_body, before)

    def test_terminal_command_fingerprint_rejects_foreign_carrier(self) -> None:
        with self.assertRaises(TerminalIntentError) as caught:
            terminal_command_sha256(object())
        self.assertEqual(
            (caught.exception.operation, caught.exception.reason),
            ("fingerprint", "invalid_command_type"),
        )


class FileTerminalIntentStoreTests(unittest.TestCase):
    def test_discovers_historical_slot_artifacts_without_following_links(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name in (
                "active.json",
                "removed.json",
                "pending.json.pending",
                "lock-only.json.lock",
                "unrelated.txt",
            ):
                (directory / name).touch()

            self.assertEqual(
                discover_file_terminal_intent_slots(
                    directory,
                    excluded_names=frozenset({"active.json"}),
                ),
                (
                    directory / "lock-only.json",
                    directory / "pending.json",
                    directory / "removed.json",
                ),
            )
            (directory / "unsafe.json").symlink_to(directory / "removed.json")
            with self.assertRaises(TerminalIntentError) as caught:
                discover_file_terminal_intent_slots(
                    directory,
                    excluded_names=frozenset({"active.json"}),
                )
            self.assertEqual(
                (caught.exception.operation, caught.exception.reason),
                ("discover", "unsafe_entry"),
            )

    def test_concrete_store_satisfies_every_capability_validator(self) -> None:
        with self._store() as owned:
            store, _record_path = owned
            for validator in (
                require_terminal_intent_load_store,
                require_terminal_intent_retirement_store,
                require_terminal_intent_store,
                require_terminal_intent_recovery_store,
                require_terminal_intent_runtime_store,
            ):
                with self.subTest(validator=validator.__name__):
                    self.assertIs(validator(store), store)

    def test_round_trips_and_retires_each_exact_terminal_command(self) -> None:
        commands = (
            prepare_attempt_complete(
                execution_attempt_ref=EXECUTION_REF,
                result_schema_id="provider.result.v1",
                canonical_result=b'{"result":"opaque"}',
            ),
            prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="model_output_invalid",
                failure_message="The model output could not be used.",
            ),
        )
        for command in commands:
            with self.subTest(command=type(command).__name__), self._store() as owned:
                store, record_path = owned
                retained = store.retain(
                    provider_attempt_key=ATTEMPT_KEY,
                    job_ref=JOB_REF,
                    command=command,
                )

                self.assertEqual(store.load(), retained)
                self.assertEqual(
                    store.retain(
                        provider_attempt_key=ATTEMPT_KEY,
                        job_ref=JOB_REF,
                        command=command,
                    ),
                    retained,
                )
                self.assertEqual(record_path.stat().st_mode & 0o777, 0o600)

                store.clear(retained)
                self.assertIsNone(store.load())

    def test_refuses_to_replace_an_unretired_command(self) -> None:
        with self._store() as owned:
            store, _record_path = owned
            store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=prepare_attempt_fail(
                    execution_attempt_ref=EXECUTION_REF,
                    failure_code="model_output_invalid",
                    failure_message="First terminal command.",
                ),
            )

            with self.assertRaises(TerminalIntentError) as caught:
                store.retain(
                    provider_attempt_key=ATTEMPT_KEY,
                    job_ref=JOB_REF,
                    command=prepare_attempt_fail(
                        execution_attempt_ref=EXECUTION_REF,
                        failure_code="model_output_invalid",
                        failure_message="Different terminal command.",
                    ),
                )

        self.assertEqual(
            (caught.exception.operation, caught.exception.reason),
            ("retain", "slot_occupied"),
        )

    def test_identity_mismatch_and_unsafe_record_fail_closed(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            retained = store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=prepare_attempt_fail(
                    execution_attempt_ref=EXECUTION_REF,
                    failure_code="model_output_invalid",
                    failure_message="Retained terminal command.",
                ),
            )
            other_origin = FileTerminalIntentStore(
                record_path,
                server_a_origin="https://other.example.test",
                provider_ref=PROVIDER_REF,
            )
            store.close()
            other_origin.acquire_runtime_ownership()
            try:
                with self.assertRaises(TerminalIntentError) as mismatch:
                    other_origin.load()
            finally:
                other_origin.close()
            self.assertEqual(mismatch.exception.reason, "server_a_origin_mismatch")

            store.acquire_runtime_ownership()
            os.chmod(record_path, 0o644)
            with self.assertRaises(TerminalIntentError) as unsafe:
                store.clear(retained)
            self.assertEqual(unsafe.exception.reason, "unsafe_record")

            linked_path = record_path.with_name("linked-terminal-intent.json")
            linked_path.symlink_to(record_path)
            linked_store = FileTerminalIntentStore(
                linked_path,
                server_a_origin=ORIGIN,
                provider_ref=PROVIDER_REF,
            )
            linked_store.acquire_runtime_ownership()
            try:
                with self.assertRaises(TerminalIntentError) as linked:
                    linked_store.load()
            finally:
                linked_store.close()
            self.assertEqual(linked.exception.reason, "unsafe_record")

    def test_runtime_owner_recovers_a_fsynced_pending_record(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            retained = store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=prepare_attempt_fail(
                    execution_attempt_ref=EXECUTION_REF,
                    failure_code="model_output_invalid",
                    failure_message="Retained terminal command.",
                ),
            )
            contender = FileTerminalIntentStore(
                record_path,
                server_a_origin=ORIGIN,
                provider_ref=PROVIDER_REF,
            )
            with self.assertRaises(TerminalIntentError) as occupied:
                contender.acquire_runtime_ownership()
            self.assertEqual(occupied.exception.reason, "already_owned")

            # Model the only crash window that leaves complete command bytes:
            # the pending file is durable but its final rename did not happen.
            pending_path = record_path.with_name(record_path.name + ".pending")
            os.replace(record_path, pending_path)
            store.close()

            successor = FileTerminalIntentStore(
                record_path,
                server_a_origin=ORIGIN,
                provider_ref=PROVIDER_REF,
            )
            successor.acquire_runtime_ownership()
            operations: list[str] = []
            real_fsync = os.fsync
            real_replace = os.replace

            def observe_fsync(descriptor: int) -> None:
                operations.append("fsync")
                real_fsync(descriptor)

            def observe_replace(source: Path, target: Path) -> None:
                operations.append("replace")
                real_replace(source, target)

            try:
                with patch(
                    "magnet_provider.terminal_intent.os.fsync",
                    side_effect=observe_fsync,
                ), patch(
                    "magnet_provider.terminal_intent.os.replace",
                    side_effect=observe_replace,
                ):
                    self.assertEqual(successor.load(), retained)
                self.assertTrue(record_path.is_file())
                self.assertFalse(pending_path.exists())
                self.assertEqual(operations, ["fsync", "replace", "fsync"])
            finally:
                successor.close()

    def test_runtime_owner_discards_only_a_torn_pending_record(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            pending_path = record_path.with_name(record_path.name + ".pending")
            self._write_pending(pending_path, b'{"command":')
            store.close()

            successor = FileTerminalIntentStore(
                record_path,
                server_a_origin=ORIGIN,
                provider_ref=PROVIDER_REF,
            )
            successor.acquire_runtime_ownership()
            try:
                with self.assertLogs(
                    "magnet_provider.provider_event_logging", level="WARNING"
                ) as logs:
                    self.assertIsNone(successor.load())
                self.assertFalse(pending_path.exists())
                self.assertEqual(
                    [record.getMessage() for record in logs.records],
                    ["provider_event='terminal_intent_incomplete_pending_discarded'"],
                )
            finally:
                successor.close()

    def test_runtime_owner_preserves_noncanonical_pending_json(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            pending_path = record_path.with_name(record_path.name + ".pending")
            self._write_pending(pending_path, b'{ "command": null }')

            with self.assertRaises(TerminalIntentError) as caught:
                store.load()

            self.assertEqual(caught.exception.reason, "invalid_record_json")
            self.assertTrue(pending_path.is_file())

    def test_runtime_owner_reports_invalid_final_json_as_corruption(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            self._write_pending(record_path, b'{"command":')

            with self.assertRaises(TerminalIntentError) as caught:
                store.load()

            self.assertEqual(caught.exception.reason, "invalid_record_syntax")

    def test_torn_pending_discard_failure_remains_retryable(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            pending_path = record_path.with_name(record_path.name + ".pending")
            self._write_pending(pending_path, b'{"command":')

            with patch(
                "magnet_provider.terminal_intent.os.unlink",
                side_effect=OSError("injected unlink failure"),
            ), self.assertRaises(TerminalIntentUnavailable) as caught:
                store.load()

            self.assertEqual(
                caught.exception.reason,
                "incomplete_pending_discard_unconfirmed",
            )
            self.assertTrue(pending_path.is_file())
            with self.assertLogs(
                "magnet_provider.provider_event_logging", level="WARNING"
            ):
                self.assertIsNone(store.load())

    def test_maximum_complete_command_fits_the_store_envelope(self) -> None:
        provider_ref = "provider:" + "p" * (
            MAX_PROVIDER_REF_CHARS - len("provider:")
        )
        job_ref = "job:" + "j" * (MAX_JOB_REF_CHARS - len("job:"))
        with self._store(
            server_a_origin="\\" * 2_048,
            provider_ref=provider_ref,
        ) as owned:
            store, record_path = owned
            retained = store.retain(
                provider_attempt_key="a" * 128,
                job_ref=job_ref,
                command=prepare_attempt_complete(
                    execution_attempt_ref=EXECUTION_REF,
                    result_schema_id="😀" * MAX_RESULT_SCHEMA_ID_CHARS,
                    canonical_result=b"x" * MAX_CANONICAL_RESULT_BYTES,
                ),
            )

            self.assertLessEqual(
                record_path.stat().st_size,
                MAX_TERMINAL_INTENT_BYTES,
            )
            self.assertEqual(store.load(), retained)

    def test_runtime_load_repairs_a_visible_but_unsynced_rename(self) -> None:
        with self._store() as owned:
            store, _record_path = owned
            command = prepare_attempt_fail(
                execution_attempt_ref=EXECUTION_REF,
                failure_code="model_output_invalid",
                failure_message="Retained terminal command.",
            )
            real_fsync = os.fsync
            sync_calls = 0

            def fail_first_directory_sync(descriptor: int) -> None:
                nonlocal sync_calls
                sync_calls += 1
                if sync_calls == 3:
                    raise OSError("injected directory sync failure")
                real_fsync(descriptor)

            with patch(
                "magnet_provider.terminal_intent.os.fsync",
                side_effect=fail_first_directory_sync,
            ):
                with self.assertRaises(TerminalIntentUnavailable):
                    store.retain(
                        provider_attempt_key=ATTEMPT_KEY,
                        job_ref=JOB_REF,
                        command=command,
                    )

                retained = store.load()

            self.assertIsNotNone(retained)
            self.assertEqual(retained.command, command)
            self.assertEqual(sync_calls, 4)

    def test_runtime_load_repairs_a_visible_but_unsynced_retirement(self) -> None:
        with self._store() as owned:
            store, record_path = owned
            retained = store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=prepare_attempt_fail(
                    execution_attempt_ref=EXECUTION_REF,
                    failure_code="model_output_invalid",
                    failure_message="Retained terminal command.",
                ),
            )
            real_fsync = os.fsync
            sync_calls = 0

            def fail_retirement_directory_sync(descriptor: int) -> None:
                nonlocal sync_calls
                sync_calls += 1
                if sync_calls == 2:
                    raise OSError("injected directory sync failure")
                real_fsync(descriptor)

            with patch(
                "magnet_provider.terminal_intent.os.fsync",
                side_effect=fail_retirement_directory_sync,
            ):
                with self.assertRaises(TerminalIntentUnavailable):
                    store.clear(retained)
                store.close()

                successor = FileTerminalIntentStore(
                    record_path,
                    server_a_origin=ORIGIN,
                    provider_ref=PROVIDER_REF,
                )
                successor.acquire_runtime_ownership()
                try:
                    self.assertIsNone(successor.load())
                finally:
                    successor.close()

            self.assertEqual(sync_calls, 3)

    class _StoreContext:
        def __init__(self, *, server_a_origin: str, provider_ref: str) -> None:
            self._temporary = tempfile.TemporaryDirectory()
            self._store: FileTerminalIntentStore | None = None
            self._server_a_origin = server_a_origin
            self._provider_ref = provider_ref

        def __enter__(self) -> tuple[FileTerminalIntentStore, Path]:
            root = Path(self._temporary.name) / "state"
            root.mkdir(mode=0o700)
            record_path = root / "terminal-intent.v1.json"
            self._store = FileTerminalIntentStore(
                record_path,
                server_a_origin=self._server_a_origin,
                provider_ref=self._provider_ref,
            )
            self._store.acquire_runtime_ownership()
            return self._store, record_path

        def __exit__(self, *_exc: object) -> None:
            if self._store is not None:
                self._store.close()
            self._temporary.cleanup()

    def _store(
        self,
        *,
        server_a_origin: str = ORIGIN,
        provider_ref: str = PROVIDER_REF,
    ) -> _StoreContext:
        return self._StoreContext(
            server_a_origin=server_a_origin,
            provider_ref=provider_ref,
        )

    def _write_pending(self, path: Path, content: bytes) -> None:
        path.write_bytes(content)
        path.chmod(0o600)


if __name__ == "__main__":
    unittest.main()
