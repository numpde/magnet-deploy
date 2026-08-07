"""Prove durable terminal obligations retain their owning HTTP contract."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from magnet_provider.attempt_outcome import prepare_attempt_fail
from magnet_provider.canonical_json import (
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    TERMINAL_INTENT_SCHEMA_ID_V1,
    TERMINAL_INTENT_SCHEMA_ID_V2,
    TerminalIntent,
    TerminalIntentError,
)


PROVIDER_REF = "provider:nmr-core"
ORIGIN = "https://api.example.test"
ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
EXECUTION_REF = "execution_attempt:sha256:" + "b" * 64
JOB_REF = "job:one"


class TerminalIntentContractBindingTests(unittest.TestCase):
    def test_new_record_explicitly_binds_provider_http_v1(self) -> None:
        with self._store() as (store, record_path):
            retained = store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=self._command(),
            )
            document = parse_canonical_json_bytes(record_path.read_bytes())

        self.assertEqual(retained.provider_http_contract_id, PROVIDER_HTTP_CONTRACT_ID)
        self.assertEqual(document["schema_id"], TERMINAL_INTENT_SCHEMA_ID_V2)
        self.assertEqual(
            document["provider_http_contract_id"],
            PROVIDER_HTTP_CONTRACT_ID,
        )

    def test_legacy_v1_record_loads_as_http_v1_without_rewriting_bytes(self) -> None:
        command = self._command()
        legacy = canonical_json_bytes(
            {
                "command": parse_canonical_json_bytes(command.canonical_body),
                "job_ref": JOB_REF,
                "provider_attempt_key": ATTEMPT_KEY,
                "provider_ref": PROVIDER_REF,
                "schema_id": TERMINAL_INTENT_SCHEMA_ID_V1,
                "server_a_origin": ORIGIN,
            }
        )
        with self._store() as (store, record_path):
            record_path.write_bytes(legacy)
            record_path.chmod(0o600)

            recovered = store.load()

            self.assertEqual(record_path.read_bytes(), legacy)

        assert recovered is not None
        self.assertEqual(
            recovered.provider_http_contract_id,
            PROVIDER_HTTP_CONTRACT_ID,
        )
        self.assertEqual(recovered.command.canonical_body, command.canonical_body)

    def test_v2_round_trip_preserves_exact_prepared_command_bytes(self) -> None:
        command = self._command()
        with self._store() as (store, _record_path):
            retained = store.retain(
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=command,
            )
            recovered = store.load()

        assert recovered is not None
        self.assertEqual(recovered, retained)
        self.assertEqual(recovered.command.canonical_body, command.canonical_body)

    def test_unsupported_http_contract_fails_before_it_can_be_retained(self) -> None:
        with self.assertRaises(TerminalIntentError) as caught:
            TerminalIntent(
                server_a_origin=ORIGIN,
                provider_http_contract_id="nmr.provider.http.v2",
                provider_ref=PROVIDER_REF,
                provider_attempt_key=ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=self._command(),
            )

        self.assertEqual(
            (caught.exception.operation, caught.exception.reason),
            ("construct", "unsupported_provider_http_contract"),
        )

    def test_unknown_v2_contract_in_durable_record_fails_closed(self) -> None:
        command = self._command()
        raw = canonical_json_bytes(
            {
                "command": parse_canonical_json_bytes(command.canonical_body),
                "job_ref": JOB_REF,
                "provider_attempt_key": ATTEMPT_KEY,
                "provider_http_contract_id": "nmr.provider.http.v2",
                "provider_ref": PROVIDER_REF,
                "schema_id": TERMINAL_INTENT_SCHEMA_ID_V2,
                "server_a_origin": ORIGIN,
            }
        )
        with self._store() as (store, record_path):
            record_path.write_bytes(raw)
            record_path.chmod(0o600)

            with self.assertRaises(TerminalIntentError) as caught:
                store.load()

        self.assertEqual(
            (caught.exception.operation, caught.exception.reason),
            ("load", "unsupported_provider_http_contract"),
        )

    def _command(self):
        return prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_REF,
            failure_code="model_output_invalid",
            failure_message="Retained terminal command.",
        )

    class _StoreContext:
        def __init__(self) -> None:
            self._temporary = tempfile.TemporaryDirectory()
            self._store: FileTerminalIntentStore | None = None

        def __enter__(self) -> tuple[FileTerminalIntentStore, Path]:
            root = Path(self._temporary.name) / "state"
            root.mkdir(mode=0o700)
            record_path = root / "terminal-intent.json"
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
