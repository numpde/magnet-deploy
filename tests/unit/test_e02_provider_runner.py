from __future__ import annotations

from provider_core.result_verbosity import ResultVerbosity

import asyncio
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GenerationExecutionFailed,
    GenerationInputRejected,
    GenerationIndeterminate,
    GenerationSucceeded,
    GenerationRequestRejected,
    GenerationUnavailable,
)
from magnet_provider_bindings.e_02_ch_nmrexp.runner import Runner
from magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend import (
    UnixRunnerBackend,
)
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_RESPONSE_SCHEMA_ID,
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    MAX_SEED,
    validate_generate_request,
)


_TEST_PERMISSION = SimpleNamespace(require_execution=lambda: None)

class ProviderRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client, self.peer = socket.socketpair()
        self.runner = Runner(self.client, request_timeout=1)

    async def asyncTearDown(self) -> None:
        self.peer.close()
        await self.runner.aclose()

    async def test_generate_requests_bounded_sampling_without_tokens(
        self,
    ) -> None:
        response = _response()
        exchange = AsyncMock(
            return_value=(RunnerTerminalOutcome.SUCCEEDED, response)
        )
        with patch.object(self.runner._session, "exchange", exchange):
            results = [
                await self.runner.generate(
                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=_client_input(),
                    provider_attempt_key=provider_attempt_key,
                )
                for provider_attempt_key in (
                    "attempt-key",
                    "attempt-key",
                    "another-attempt-key",
                )
            ]

        for outcome, observed in results:
            self.assertIs(outcome, RunnerTerminalOutcome.SUCCEEDED)
            self.assertIs(observed, response)
        requests = tuple(call.args[0] for call in exchange.await_args_list)
        request = requests[0]
        self.assertIs(validate_generate_request(request), request)
        decode = request["decode"]
        self.assertIsInstance(decode, dict)
        self.assertIs(decode["do_sample"], True)
        self.assertGreater(decode["num_return_sequences"], 1)
        self.assertIsNotNone(decode["top_p"])
        self.assertIs(type(request["seed"]), int)
        self.assertGreaterEqual(request["seed"], 0)
        self.assertLessEqual(request["seed"], MAX_SEED)
        self.assertEqual(requests[0]["seed"], requests[1]["seed"])
        self.assertNotEqual(requests[0]["seed"], requests[2]["seed"])

    async def test_execution_failure_retires_the_current_boot(self) -> None:
        with patch.object(
            self.runner._session,
            "exchange",
            new=AsyncMock(
                return_value=(RunnerTerminalOutcome.EXECUTION_FAILED, {})
            ),
        ):
            outcome, _response_document = await self.runner.generate(
                result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                client_input=_client_input(),
                provider_attempt_key="attempt-key",
            )

        self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
        self.assertFalse(self.runner.is_reusable)

    async def test_model_input_validation_uses_the_same_serial_session(self) -> None:
        response = {"request_id": 1, "schema_id": "ignored-by-mock"}
        exchange = AsyncMock(
            return_value=(RunnerTerminalOutcome.SUCCEEDED, response)
        )
        with patch.object(self.runner._session, "exchange", exchange):
            outcome, observed = await self.runner.validate_model_input(
                client_input=_client_input(),
            )

        self.assertIs(outcome, RunnerTerminalOutcome.SUCCEEDED)
        self.assertIs(observed, response)
        request = exchange.await_args.args[0]
        self.assertEqual(request["request_id"], 1)
        self.assertEqual(set(request), {"model_input", "request_id", "schema_id"})


class UnixRunnerBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_preserves_exact_exported_bytes(self) -> None:
        response = _response()
        backend, owner = _backend()
        owner.use.return_value = (RunnerTerminalOutcome.SUCCEEDED, response)
        result = await backend.generate(report_condition=_TEST_PERMISSION,
            client_input=_client_input(), provider_attempt_key="attempt-key",
            result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
        )
        self.assertEqual(result, GenerationSucceeded(response["result_json"].encode("utf-8")))

    async def test_validated_failure_outcomes_keep_their_classification(self) -> None:
        diagnostic = "Cannot prepare model input: loaded admission changed."
        for outcome, response, expected in (
            (
                RunnerTerminalOutcome.REQUEST_REJECTED,
                {
                    "diagnostic": diagnostic,
                    "request_id": 1,
                    "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                },
                GenerationRequestRejected(ProviderDiagnosticText(diagnostic)),
            ),
            (
                RunnerTerminalOutcome.EXECUTION_FAILED,
                {
                    "diagnostic": diagnostic,
                    "request_id": 1,
                    "schema_id": GENERATE_FAILED_SCHEMA_ID,
                    "failure_kind": "other",
                },
                GenerationExecutionFailed(ProviderDiagnosticText(diagnostic)),
            ),
            (
                RunnerTerminalOutcome.REQUEST_REJECTED,
                {
                    "diagnostic": diagnostic,
                    "request_id": 1,
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
                GenerationInputRejected(ProviderDiagnosticText(diagnostic)),
            ),
        ):
            with self.subTest(outcome=outcome):
                backend, owner = _backend()
                owner.use.return_value = (outcome, response)

                result = await backend.generate(report_condition=_TEST_PERMISSION,

                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=_client_input(),
                    provider_attempt_key="attempt-key",
                )

                self.assertEqual(result, expected)
                self.assertEqual(owner.use.await_count, 1)

    async def test_model_input_rejection_retains_the_validated_diagnostic(self) -> None:
        backend, owner = _backend()
        diagnostic = "Cannot prepare model input: solvent='unknown' has no mapping."
        owner.use.return_value = (
            RunnerTerminalOutcome.REQUEST_REJECTED,
            {
                "diagnostic": diagnostic,
                "request_id": 1,
                "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
            },
        )

        result = await backend.validate_model_input(report_condition=_TEST_PERMISSION, client_input=_client_input())

        self.assertEqual(
            result,
            GenerationInputRejected(ProviderDiagnosticText(diagnostic)),
        )

    async def test_startup_timeout_is_generation_unavailability(self) -> None:
        backend, owner = _backend()
        failure = TimeoutError("exact startup timeout")
        owner.ensure_ready.side_effect = failure

        with self.assertRaises(GenerationUnavailable) as raised:
            await backend.ensure_ready()

        self.assertIs(raised.exception.__cause__, failure)

    async def test_uncertain_exchange_is_generation_indeterminate(self) -> None:
        backend, owner = _backend()
        failure = RunnerRequestIndeterminate()
        owner.use.side_effect = failure

        with self.assertRaises(GenerationIndeterminate) as raised:
            await backend.generate(report_condition=_TEST_PERMISSION,
                result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                client_input=_client_input(),
                provider_attempt_key="attempt-key",
            )

        self.assertIs(raised.exception.__cause__, failure)

    async def test_close_delegates_and_preserves_cancellation(self) -> None:
        backend, owner = _backend()
        await backend.aclose()
        owner.aclose.assert_awaited_once_with()

        cancelled_backend, cancelled_owner = _backend()
        cancelled_owner.aclose.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await cancelled_backend.aclose()


def _backend() -> tuple[UnixRunnerBackend, SimpleNamespace]:
    owner = SimpleNamespace(
        is_closed=False,
        ensure_ready=AsyncMock(),
        use=AsyncMock(),
        aclose=AsyncMock(),
    )

    class OwnerFactory:
        def __class_getitem__(cls, _item: object) -> type[OwnerFactory]:
            return cls

        def __new__(cls, **_kwargs: object) -> SimpleNamespace:
            return owner

    with patch(
        "magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend."
        "NativeRunnerBootOwner",
        OwnerFactory,
    ):
        backend = UnixRunnerBackend(
            max_retries=0,
            socket_path="/run/test/runner.sock",
            startup_timeout=1,
            request_timeout=1,
        )
    return backend, owner


def _response() -> dict[str, JsonValue]:
    return {
        "request_id": 1, "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "result_json": '{"candidates":[{"smiles":"CCO","future_score":-0.125}]}',
    }


def _client_input() -> ClientNmrInput:
    peak = {
        "integral": 1.0,
        "j_vals": [],
        "multiplicity": "s",
        "shift_hi": 50.0,
        "shift_lo": 50.0,
    }
    return ClientNmrInput.from_json_dict(
        {
            "atom_inventory": [
                {
                    "atomic_number": 6,
                    "isotope": 0,
                    "formal_charge": 0,
                    "count": 2,
                }
            ],
            "nmr": {
                "1H": {
                    "mhz": 400.0,
                    "peaks": [peak.copy()],
                    "solvent": "CDCl3",
                },
                "13C": {
                    "mhz": 100.0,
                    "peaks": [peak.copy()],
                    "solvent": "CDCl3",
                },
            },
        }
    )


if __name__ == "__main__":
    unittest.main()
