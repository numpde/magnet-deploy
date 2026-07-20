from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.attempt_outcome import (
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    TerminalIntentError,
    TerminalIntentUnavailable,
)


PROVIDER_REF = "provider:nmr-core"
ORIGIN = "https://api.example.test"
ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64
JOB_REF = "job:one"


class FileTerminalIntentStoreTests(unittest.TestCase):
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

        self.assertEqual((caught.exception.operation, caught.exception.reason), (
            "retain",
            "slot_occupied",
        ))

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
            try:
                self.assertEqual(successor.load(), retained)
                self.assertTrue(record_path.is_file())
                self.assertFalse(pending_path.exists())
            finally:
                successor.close()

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
        def __init__(self) -> None:
            self._temporary = tempfile.TemporaryDirectory()
            self._store: FileTerminalIntentStore | None = None

        def __enter__(self) -> tuple[FileTerminalIntentStore, Path]:
            root = Path(self._temporary.name) / "state"
            root.mkdir(mode=0o700)
            record_path = root / "terminal-intent.v1.json"
            self._store = FileTerminalIntentStore(
                record_path,
                server_a_origin=ORIGIN,
                provider_ref=PROVIDER_REF,
            )
            self._store.acquire_runtime_ownership()
            return self._store, record_path

        def __exit__(self, *_exc: object) -> None:
            if self._store is not None:
                self._store.close()
            self._temporary.cleanup()

    def _store(self) -> _StoreContext:
        return self._StoreContext()


if __name__ == "__main__":
    unittest.main()
