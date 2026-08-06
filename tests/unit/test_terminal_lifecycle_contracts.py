"""Prove exact terminal lifecycle capability and carrier contracts."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
import tempfile
import unittest
from unittest.mock import Mock

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    prepare_attempt_complete,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.run_outcome as _run_outcome
from magnet_provider.terminal_delivery import deliver_retained_terminal_intent
from magnet_provider.terminal_intent import (
    FileTerminalIntentStore,
    TerminalIntent,
    TerminalIntentUnavailable,
    require_terminal_intent_load_store,
    require_terminal_intent_recovery_store,
    require_terminal_intent_retirement_store,
    require_terminal_intent_runtime_store,
    require_terminal_intent_store,
)


PROVIDER_REF = "provider:one"
PROVIDER_ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
JOB_REF = "job:one"
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
CANONICAL_RESULT = canonical_json_bytes({"result": "exact"})
RESULT_FINGERPRINT = "sha256:" + sha256(CANONICAL_RESULT).hexdigest()
ANALYSIS_RESULT_REF = "analysis_result:sha256:" + sha256(
    canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "result_fingerprint": RESULT_FINGERPRINT,
            "result_schema_id": RESULT_SCHEMA_ID,
        }
    )
).hexdigest()


def _command():
    return prepare_attempt_complete(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        result_schema_id=RESULT_SCHEMA_ID,
        canonical_result=CANONICAL_RESULT,
    )


def _intent() -> TerminalIntent:
    return TerminalIntent(
        server_a_origin="https://server-a.test",
        provider_ref=PROVIDER_REF,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        job_ref=JOB_REF,
        command=_command(),
    )


def _complete_response() -> bytes:
    return canonical_json_bytes(
        {
            "analysis_result_ref": ANALYSIS_RESULT_REF,
            "committed_at": "2026-07-13T12:35:00Z",
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "replayed": False,
            "result_byte_length": len(CANONICAL_RESULT),
            "result_fingerprint": RESULT_FINGERPRINT,
            "result_schema_id": RESULT_SCHEMA_ID,
            "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
        }
    )


async def _unexpected_store_retry(_error: TerminalIntentUnavailable) -> bool:
    raise AssertionError("store retry was not expected")


async def _unexpected_redelivery() -> bool:
    raise AssertionError("redelivery was not expected")


class TerminalIntentCapabilityTests(unittest.TestCase):
    def test_exact_capability_lattice(self) -> None:
        load = Mock()
        clear = Mock()
        retain = Mock()
        claim = Mock()
        close = Mock()

        load_only = SimpleNamespace(load=load)
        self.assertIs(require_terminal_intent_load_store(load_only), load_only)
        for validator in (
            require_terminal_intent_retirement_store,
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(load_only_rejects=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(load_only)

        retirement_only = SimpleNamespace(clear=clear)
        self.assertIs(
            require_terminal_intent_retirement_store(retirement_only),
            retirement_only,
        )
        for validator in (
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        ):
            with self.subTest(retirement_only_rejects=validator.__name__):
                with self.assertRaises(TypeError):
                    validator(retirement_only)

        live = SimpleNamespace(retain=retain, clear=clear)
        self.assertIs(require_terminal_intent_store(live), live)
        self.assertFalse(hasattr(live, "load"))
        self.assertFalse(hasattr(live, "acquire_runtime_ownership"))
        self.assertFalse(hasattr(live, "close"))

        recovery = SimpleNamespace(
            load=load,
            clear=clear,
            acquire_runtime_ownership=claim,
        )
        self.assertIs(require_terminal_intent_load_store(recovery), recovery)
        self.assertIs(
            require_terminal_intent_retirement_store(recovery), recovery
        )
        self.assertIs(require_terminal_intent_recovery_store(recovery), recovery)
        self.assertFalse(hasattr(recovery, "retain"))
        self.assertFalse(hasattr(recovery, "close"))

        runtime = SimpleNamespace(
            load=load,
            clear=clear,
            retain=retain,
            acquire_runtime_ownership=claim,
            close=close,
        )
        validators = (
            require_terminal_intent_load_store,
            require_terminal_intent_retirement_store,
            require_terminal_intent_store,
            require_terminal_intent_recovery_store,
            require_terminal_intent_runtime_store,
        )
        for validator in validators:
            with self.subTest(runtime_satisfies=validator.__name__):
                self.assertIs(validator(runtime), runtime)
        for operation in (load, clear, retain, claim, close):
            operation.assert_not_called()

    def test_each_validator_rejects_each_owned_missing_or_noncallable_method(self) -> None:
        cases = (
            (require_terminal_intent_load_store, ("load",)),
            (require_terminal_intent_retirement_store, ("clear",)),
            (require_terminal_intent_store, ("clear", "retain")),
            (
                require_terminal_intent_recovery_store,
                ("load", "clear", "acquire_runtime_ownership"),
            ),
            (
                require_terminal_intent_runtime_store,
                ("load", "clear", "retain", "acquire_runtime_ownership", "close"),
            ),
        )
        for validator, required in cases:
            for method in required:
                for replacement in (None, object()):
                    with self.subTest(
                        validator=validator.__name__,
                        method=method,
                        replacement=replacement,
                    ):
                        ports = {
                            "load": Mock(),
                            "clear": Mock(),
                            "retain": Mock(),
                            "acquire_runtime_ownership": Mock(),
                            "close": Mock(),
                        }
                        if replacement is None:
                            del ports[method]
                        else:
                            ports[method] = replacement
                        with self.assertRaises(TypeError):
                            validator(SimpleNamespace(**ports))
                        for value in ports.values():
                            if isinstance(value, Mock):
                                value.assert_not_called()

    def test_concrete_filesystem_store_satisfies_every_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = FileTerminalIntentStore(
                Path(directory) / "terminal-intent.v1.json",
                server_a_origin="https://server-a.test",
                provider_ref=PROVIDER_REF,
            )
            for validator in (
                require_terminal_intent_load_store,
                require_terminal_intent_retirement_store,
                require_terminal_intent_store,
                require_terminal_intent_recovery_store,
                require_terminal_intent_runtime_store,
            ):
                with self.subTest(validator=validator.__name__):
                    self.assertIs(validator(store), store)


class TerminalRetirementCapabilityTests(unittest.IsolatedAsyncioTestCase):
    class _Client:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def complete_attempt(self, _command: object, /) -> bytes:
            self.calls.append("complete")
            return _complete_response()

        async def fail_attempt(self, _command: object, /) -> object:
            raise AssertionError("fail was not expected")

        async def read_execution_attempt(self, _execution_attempt_ref: str, /) -> object:
            raise AssertionError("read was not expected")

    async def test_retained_delivery_accepts_a_clear_only_store(self) -> None:
        intent = _intent()
        calls: list[TerminalIntent] = []

        class ClearOnly:
            def clear(self, candidate: TerminalIntent, /) -> None:
                calls.append(candidate)

        store = ClearOnly()
        client = self._Client()
        outcome = await deliver_retained_terminal_intent(
            intent,
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_client=client,
            prior_delivery_commit_possible=False,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertIs(type(outcome), AttemptCompleteReceipt)
        self.assertEqual(calls, [intent])
        self.assertEqual(client.calls, ["complete"])
        self.assertFalse(hasattr(store, "retain"))
        self.assertFalse(hasattr(store, "load"))
        self.assertFalse(hasattr(store, "acquire_runtime_ownership"))
        self.assertFalse(hasattr(store, "close"))

    async def test_missing_or_noncallable_clear_fails_before_provider_effects(self) -> None:
        for store in (object(), SimpleNamespace(clear=object())):
            with self.subTest(store=store):
                client = self._Client()
                with self.assertRaises(TypeError):
                    await deliver_retained_terminal_intent(
                        _intent(),
                        event_logging=ProviderEventLogging.load(),
                        terminal_intents=store,  # type: ignore[arg-type]
                        provider_client=client,
                        prior_delivery_commit_possible=False,
                        wait_before_redelivery=_unexpected_redelivery,
                        wait_before_retirement_retry=_unexpected_store_retry,
                    )
                self.assertEqual(client.calls, [])

    async def test_foreign_retirement_result_fails_closed_once(self) -> None:
        intent = _intent()
        foreign = object()
        retirement_calls: list[TerminalIntent] = []
        retry_calls = 0

        class InvalidRetirement:
            def clear(self, candidate: TerminalIntent, /) -> object:
                retirement_calls.append(candidate)
                return foreign

        async def retirement_retry(_error: TerminalIntentUnavailable) -> bool:
            nonlocal retry_calls
            retry_calls += 1
            return True

        client = self._Client()
        with self.assertRaises(_run_outcome.FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                intent,
                event_logging=ProviderEventLogging.load(),
                terminal_intents=InvalidRetirement(),
                provider_client=client,
                prior_delivery_commit_possible=False,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=retirement_retry,
            )

        self.assertEqual(
            raised.exception.reason,
            "terminal_intent_retirement_result",
        )
        self.assertIsNone(raised.exception.reconciliation)
        self.assertEqual(retirement_calls, [intent])
        self.assertEqual(retry_calls, 0)
        self.assertEqual(client.calls, ["complete"])
        self.assertNotIn(repr(foreign), str(raised.exception))
        self.assertNotIn(repr(foreign), repr(raised.exception))


class RunOutcomeMembershipTests(unittest.TestCase):
    def _terminal_evidence(self, cls: type[object]) -> object:
        return cls(
            reason=_run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "f" * 64,
        )

    def test_terminal_reconciliation_predicate_is_exact(self) -> None:
        for cls in (
            _run_outcome.CompleteReconciliationNeeded,
            _run_outcome.FailReconciliationNeeded,
        ):
            value = self._terminal_evidence(cls)
            with self.subTest(cls=cls.__name__):
                self.assertTrue(
                    _run_outcome.is_terminal_reconciliation_evidence(value)
                )

        class CompleteSubclass(_run_outcome.CompleteReconciliationNeeded):
            pass

        class Lookalike:
            pass

        subclass = CompleteSubclass(
            reason=_run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "f" * 64,
        )
        self.assertFalse(
            _run_outcome.is_terminal_reconciliation_evidence(subclass)
        )
        self.assertFalse(
            _run_outcome.is_terminal_reconciliation_evidence(Lookalike())
        )

    def test_runtime_type_sets_are_derived_and_preserve_flattened_membership(self) -> None:
        terminal_types = get_args(_run_outcome.TerminalReconciliationEvidence)
        self.assertEqual(
            _run_outcome._TERMINAL_RECONCILIATION_EVIDENCE_TYPES,
            terminal_types,
        )
        self.assertEqual(
            set(terminal_types),
            {
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
            },
        )
        reconciliation_types = set(get_args(_run_outcome.ReconciliationEvidence))
        self.assertEqual(
            reconciliation_types,
            {
                _run_outcome.StartReconciliationNeeded,
                _run_outcome.AnalysisReconciliationNeeded,
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
                _run_outcome.InvalidStartResponseEvidence,
                _run_outcome.DriftingStartResponseEvidence,
                _run_outcome.InvalidCompleteResponseEvidence,
                _run_outcome.DriftingCompleteResponseEvidence,
                _run_outcome.InvalidFailResponseEvidence,
                _run_outcome.DriftingFailResponseEvidence,
            },
        )
        terminal_intent_types = set(get_args(_run_outcome.TerminalIntentOutcome))
        self.assertEqual(
            terminal_intent_types,
            {
                AttemptCompleteReceipt,
                AttemptFailReceipt,
                _run_outcome.JobCancelled,
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
            },
        )
        run_one_types = set(get_args(_run_outcome.RunOneOutcome))
        self.assertEqual(
            run_one_types,
            {
                AttemptCompleteReceipt,
                AttemptFailReceipt,
                _run_outcome.ExistingInProgress,
                _run_outcome.ExistingTerminal,
                _run_outcome.SelectionNotAdmitted,
                _run_outcome.StaleSelection,
                _run_outcome.InputReadUnavailable,
                _run_outcome.AnalysisProcessorUnavailable,
                _run_outcome.JobCancelled,
                _run_outcome.StartConflict,
                _run_outcome.StartNotDelivered,
                _run_outcome.StartReconciliationNeeded,
                _run_outcome.CompleteReconciliationNeeded,
                _run_outcome.FailReconciliationNeeded,
                _run_outcome.AnalysisReconciliationNeeded,
            },
        )
        self.assertTrue(
            set(get_args(_run_outcome.AuthoritativeTerminalOutcome)).isdisjoint(
                terminal_types
            )
        )


if __name__ == "__main__":
    unittest.main()
