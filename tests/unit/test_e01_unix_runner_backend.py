from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, call, patch, sentinel

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import JsonValue
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GeneratedCandidate,
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationSucceeded,
    E01GenerationRejected,
    E01GenerationUnavailable,
    E01ModelInputRejected,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import (
    E01UnixRunnerBackend,
    _generation_result,
    _open_e01_boot,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_FRAME_BYTES,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    receive_document,
    send_document,
    validate_generate_request,
    validate_ready_document,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSessionClosed,
    RunnerTerminalOutcome,
)


class E01UnixRunnerBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_validation_rejection_retains_exact_diagnostic(self) -> None:
        backend = E01UnixRunnerBackend(
            socket_path="/tmp/runner.sock",
            startup_timeout=1,
            request_timeout=1,
        )
        diagnostic = "Cannot prepare model input: solvent 'other' is unsupported."
        with patch.object(
            backend._owner,
            "use",
            new=AsyncMock(return_value=(
                RunnerTerminalOutcome.REQUEST_REJECTED,
                {
                    "diagnostic": diagnostic,
                    "request_id": 1,
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
            )),
        ):
            result = await backend.validate_model_input(client_input=_client_input())

        self.assertEqual(
            result,
            E01ModelInputRejected(ProviderDiagnosticText(diagnostic)),
        )
        await backend.aclose()

    async def test_generation_rejection_retains_exact_diagnostic(self) -> None:
        backend = E01UnixRunnerBackend(
            socket_path="/tmp/runner.sock",
            startup_timeout=1,
            request_timeout=1,
        )
        diagnostic = "Cannot prepare model input: loaded admission changed."
        with patch.object(
            backend._owner,
            "use",
            new=AsyncMock(return_value=(
                RunnerTerminalOutcome.REQUEST_REJECTED,
                {
                    "diagnostic": diagnostic,
                    "request_id": 1,
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
            )),
        ):
            result = await backend.generate(
                client_input=_client_input(),
                generation_intent=GenerationIntent(),
                provider_attempt_key="e01-test-attempt",
            )

        self.assertEqual(
            result,
            E01ModelInputRejected(ProviderDiagnosticText(diagnostic)),
        )
        await backend.aclose()

    async def test_readiness_translates_only_bounded_boot_absence(self) -> None:
        backend = E01UnixRunnerBackend(
            socket_path="/tmp/runner.sock",
            startup_timeout=1,
            request_timeout=1,
        )
        with patch.object(
            backend._owner,
            "ensure_ready",
            new=AsyncMock(side_effect=TimeoutError("private timeout")),
        ):
            with self.assertRaises(E01GenerationUnavailable) as raised:
                await backend.ensure_ready()

        self.assertIsInstance(raised.exception.__cause__, TimeoutError)
        with patch.object(
            backend._owner,
            "ensure_ready",
            new=AsyncMock(side_effect=RuntimeError("fatal readiness")),
        ):
            with self.assertRaisesRegex(RuntimeError, "fatal readiness"):
                await backend.ensure_ready()
        await backend.aclose()

    def test_opener_retries_closed_session_with_one_startup_authority(self) -> None:
        with (
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend._open_ready_runner_session",
                side_effect=(RunnerSessionClosed(), sentinel.connection),
            ) as open_session,
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend.E01Runner",
                return_value=sentinel.runner,
            ) as runner,
        ):
            result = _open_e01_boot(
                "/run/runner.sock", 7, startup_deadline=11, interrupt_fd=13
            )

        self.assertIs(result, sentinel.runner)
        expected = call(
            "/run/runner.sock",
            startup_deadline=11,
            maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_ready=validate_ready_document,
            interrupt_fd=13,
        )
        self.assertEqual(open_session.call_args_list, [expected, expected])
        runner.assert_called_once_with(sentinel.connection, request_timeout=7)

    def test_opener_abandons_connection_if_runner_construction_fails(self) -> None:
        target = (
            "magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend."
        )
        with (
            patch(target + "_open_ready_runner_session", return_value=sentinel.connection),
            patch(target + "E01Runner", side_effect=ValueError("invalid boot")),
            patch(target + "abandon_runner_socket") as abandon,
            self.assertRaisesRegex(ValueError, "invalid boot"),
        ):
            _open_e01_boot(
                "/run/runner.sock", 7, startup_deadline=11, interrupt_fd=13
            )

        abandon.assert_called_once_with(sentinel.connection)

    def test_rejects_invalid_composition_timeouts(self) -> None:
        for value in (True, 0, float("inf"), 10**1000):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "finite and positive"):
                    E01UnixRunnerBackend(
                        socket_path="/tmp/runner.sock",
                        startup_timeout=value,
                        request_timeout=1,
                    )

    async def test_pipe_acquisition_failure_leaves_backend_idle_and_closable(
        self,
    ) -> None:
        backend = E01UnixRunnerBackend(
            socket_path="/tmp/runner.sock",
            startup_timeout=1,
            request_timeout=1,
        )
        with patch(
            "magnet_provider.single_runner_boot_owner.os.pipe2",
            side_effect=OSError("too many open files"),
        ):
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "too many open files"):
                    await backend.ensure_ready()

        await asyncio.wait_for(backend.aclose(), timeout=1)
        await backend.aclose()

    async def test_reuses_one_boot_and_replaces_it_only_for_later_work(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            server = _ScriptedBootServer(
                socket_path,
                (
                    (
                        RunnerTerminalOutcome.SUCCEEDED,
                        RunnerTerminalOutcome.REQUEST_REJECTED,
                        RunnerTerminalOutcome.EXECUTION_FAILED,
                    ),
                    (RunnerTerminalOutcome.SUCCEEDED,),
                ),
            )
            server.start()
            self.assertTrue(await asyncio.to_thread(server.published.wait, 1))
            backend = E01UnixRunnerBackend(
                socket_path=socket_path,
                startup_timeout=2,
                request_timeout=1,
            )
            try:
                await backend.ensure_ready()
                await backend.ensure_ready()
                for expected in (
                    E01GenerationSucceeded,
                    E01GenerationRejected,
                    E01GenerationFailed,
                ):
                    result = await backend.generate(
                        client_input=_client_input(),
                        generation_intent=GenerationIntent(),
                        provider_attempt_key="boot-backend-test",
                    )
                    self.assertIs(type(result), expected)

                with self.assertRaisesRegex(RuntimeError, "not ready"):
                    await backend.generate(
                        client_input=_client_input(),
                        generation_intent=GenerationIntent(),
                        provider_attempt_key="boot-backend-test",
                    )
                await backend.ensure_ready()
                result = await backend.generate(
                    client_input=_client_input(),
                    generation_intent=GenerationIntent(),
                    provider_attempt_key="boot-backend-test",
                )
                self.assertIs(type(result), E01GenerationSucceeded)
            finally:
                await backend.aclose()
                server.join()

            self.assertEqual(server.accepted_boots, 2)
            self.assertEqual(server.failures, [])

    async def test_replaces_cached_boot_if_its_idle_peer_already_closed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            server = _ScriptedBootServer(
                socket_path,
                ((), (RunnerTerminalOutcome.SUCCEEDED,)),
            )
            server.start()
            self.assertTrue(await asyncio.to_thread(server.published.wait, 1))
            backend = E01UnixRunnerBackend(
                socket_path=socket_path,
                startup_timeout=2,
                request_timeout=1,
            )
            try:
                await backend.ensure_ready()
                self.assertTrue(
                    await asyncio.to_thread(server.idle_boot_closed.wait, 1)
                )
                await backend.ensure_ready()
                result = await backend.generate(
                    client_input=_client_input(),
                    generation_intent=GenerationIntent(),
                    provider_attempt_key="boot-backend-test",
                )
                self.assertIs(type(result), E01GenerationSucceeded)
            finally:
                await backend.aclose()
                server.join()

            self.assertEqual(server.accepted_boots, 2)
            self.assertEqual(server.failures, [])

    def test_projects_detached_success_and_discards_failure_payloads(self) -> None:
        response: dict[str, JsonValue] = {
            "branch": "nmr",
            "candidates": [
                {"text": "CN", "token_ids": [1, 2], "tokens": ["C", "N"]}
            ],
            "decode": {"num_return_sequences": 1},
            "model_input": {"atom_counts": {"C": 1, "N": 1}},
            "request_id": 9,
            "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
            "seed": 41,
        }

        result = _generation_result(RunnerTerminalOutcome.SUCCEEDED, response)

        self.assertEqual(
            result,
            E01GenerationSucceeded(
                candidates=(
                    E01GeneratedCandidate("CN", (1, 2), ("C", "N")),
                ),
                decode={"num_return_sequences": 1},
                model_input={"atom_counts": {"C": 1, "N": 1}},
                seed=41,
            ),
        )
        response["candidates"][0]["tokens"][0] = "mutated"
        response["decode"]["num_return_sequences"] = 7
        response["model_input"]["atom_counts"]["C"] = 99
        self.assertEqual(result.candidates[0].tokens, ("C", "N"))
        self.assertEqual(result.decode, {"num_return_sequences": 1})
        self.assertEqual(
            result.model_input,
            {"atom_counts": {"C": 1, "N": 1}},
        )

        for outcome, expected in (
            (
                RunnerTerminalOutcome.REQUEST_REJECTED,
                E01GenerationRejected(
                    ProviderDiagnosticText("scripted runner failure")
                ),
            ),
            (
                RunnerTerminalOutcome.EXECUTION_FAILED,
                E01GenerationFailed(
                    ProviderDiagnosticText("scripted runner failure")
                ),
            ),
        ):
            with self.subTest(outcome=outcome):
                response["diagnostic"] = "scripted runner failure"
                self.assertEqual(_generation_result(outcome, response), expected)

    def test_projects_each_selected_evidence_shape_without_invention(self) -> None:
        cases = (
            ({"text": "CN"}, E01GeneratedCandidate("CN", None, None)),
            (
                {"text": "CN", "token_ids": [1, 2]},
                E01GeneratedCandidate("CN", (1, 2), None),
            ),
            (
                {"text": "CN", "tokens": ["C", "N"]},
                E01GeneratedCandidate("CN", None, ("C", "N")),
            ),
            (
                {"text": "CN", "token_ids": [1, 2], "tokens": ["C", "N"]},
                E01GeneratedCandidate("CN", (1, 2), ("C", "N")),
            ),
        )
        for candidate, expected in cases:
            with self.subTest(candidate=candidate):
                response: dict[str, JsonValue] = {
                    "branch": "nmr",
                    "candidates": [candidate],
                    "decode": {"num_return_sequences": 1},
                    "model_input": {"atom_counts": {"C": 1, "N": 1}},
                    "request_id": 9,
                    "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
                    "seed": 41,
                }

                result = _generation_result(
                    RunnerTerminalOutcome.SUCCEEDED,
                    response,
                )

                self.assertEqual(result.candidates, (expected,))

    async def test_refuses_hidden_queueing_during_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = _private_listener(socket_path)
            request_started = threading.Event()
            release = threading.Event()
            failures: list[BaseException] = []

            def serve() -> None:
                try:
                    with listener:
                        connection, _ = listener.accept()
                        with connection:
                            send_document(
                                connection,
                                {"schema_id": READY_SCHEMA_ID},
                            )
                            request = validate_generate_request(
                                receive_document(connection)
                            )
                            request_started.set()
                            if not release.wait(timeout=2):
                                raise AssertionError("request was not released")
                            send_document(connection, _success_response(request))
                            try:
                                receive_document(connection)
                            except RunnerSessionClosed:
                                pass
                except BaseException as error:
                    failures.append(error)

            peer = threading.Thread(target=serve, daemon=True)
            peer.start()
            backend = E01UnixRunnerBackend(
                socket_path=socket_path,
                startup_timeout=1,
                request_timeout=1,
            )
            try:
                with self.assertRaisesRegex(RuntimeError, "not ready"):
                    await backend.generate(
                        client_input=_client_input(),
                        generation_intent=GenerationIntent(),
                        provider_attempt_key="boot-backend-test",
                    )
                await backend.ensure_ready()
                generation = asyncio.create_task(
                    backend.generate(
                        client_input=_client_input(),
                        generation_intent=GenerationIntent(),
                        provider_attempt_key="boot-backend-test",
                    )
                )
                self.assertTrue(
                    await asyncio.to_thread(request_started.wait, 1)
                )
                with self.assertRaisesRegex(RuntimeError, "already active"):
                    await backend.generate(
                        client_input=_client_input(),
                        generation_intent=GenerationIntent(),
                        provider_attempt_key="boot-backend-test",
                    )
                with self.assertRaisesRegex(RuntimeError, "operation is active"):
                    await backend.ensure_ready()
                release.set()
                await generation
            finally:
                release.set()
                await backend.aclose()
                peer.join(timeout=1)
                listener.close()
            self.assertFalse(peer.is_alive())
            self.assertEqual(failures, [])

    async def test_cancellation_interrupts_startup_and_close_is_idempotent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            backend = E01UnixRunnerBackend(
                socket_path=os.path.join(directory, "missing.sock"),
                startup_timeout=30,
                request_timeout=1,
            )
            opening = asyncio.create_task(backend.ensure_ready())
            await asyncio.sleep(0.02)
            opening.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(opening, timeout=1)
            await backend.aclose()
            await backend.aclose()

        self.assertFalse(
            any(
                thread.name.startswith("model runner-startup")
                for thread in threading.enumerate()
            )
        )

    async def test_close_interrupts_startup_owned_by_another_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            backend = E01UnixRunnerBackend(
                socket_path=os.path.join(directory, "missing.sock"),
                startup_timeout=30,
                request_timeout=1,
            )
            opening = asyncio.create_task(backend.ensure_ready())
            await asyncio.sleep(0.02)
            await asyncio.wait_for(backend.aclose(), timeout=1)
            with self.assertRaisesRegex(RuntimeError, "owner is closed"):
                await opening
            await backend.aclose()

    async def test_close_interrupts_an_active_request_and_joins_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = _private_listener(socket_path)
            request_started = threading.Event()
            peer_stopped = threading.Event()

            def serve_without_response() -> None:
                try:
                    with listener:
                        connection, _ = listener.accept()
                        with connection:
                            send_document(
                                connection,
                                {"schema_id": READY_SCHEMA_ID},
                            )
                            receive_document(connection)
                            request_started.set()
                            connection.recv(1)
                finally:
                    peer_stopped.set()

            peer = threading.Thread(target=serve_without_response, daemon=True)
            peer.start()
            backend = E01UnixRunnerBackend(
                socket_path=socket_path,
                startup_timeout=1,
                request_timeout=30,
            )
            await backend.ensure_ready()
            generation = asyncio.create_task(
                backend.generate(
                    client_input=_client_input(),
                    generation_intent=GenerationIntent(),
                    provider_attempt_key="boot-backend-test",
                )
            )
            self.assertTrue(await asyncio.to_thread(request_started.wait, 1))
            await backend.aclose()
            with self.assertRaises(E01GenerationIndeterminate) as raised:
                await generation
            self.assertIsInstance(
                raised.exception.__cause__, RunnerRequestIndeterminate
            )
            peer.join(timeout=1)
            listener.close()
            self.assertFalse(peer.is_alive())
            self.assertTrue(peer_stopped.is_set())


class _ScriptedBootServer:
    def __init__(
        self,
        socket_path: str,
        boots: tuple[tuple[RunnerTerminalOutcome, ...], ...],
    ) -> None:
        self._socket_path = socket_path
        self._boots = boots
        self.published = threading.Event()
        self.idle_boot_closed = threading.Event()
        self.accepted_boots = 0
        self.failures: list[BaseException] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self) -> None:
        self._thread.join(timeout=2)
        if self._thread.is_alive():
            raise AssertionError("scripted runner server did not stop")

    def _serve(self) -> None:
        try:
            for outcomes in self._boots:
                Path(self._socket_path).unlink(missing_ok=True)
                listener = _private_listener(self._socket_path)
                self.published.set()
                with listener:
                    connection, _ = listener.accept()
                    self.accepted_boots += 1
                    with connection:
                        send_document(
                            connection,
                            {"schema_id": READY_SCHEMA_ID},
                        )
                        if not outcomes:
                            connection.close()
                            self.idle_boot_closed.set()
                            continue
                        for outcome in outcomes:
                            request = validate_generate_request(
                                receive_document(connection)
                            )
                            send_document(
                                connection,
                                _response(request, outcome),
                            )
                        try:
                            receive_document(connection)
                        except RunnerSessionClosed:
                            pass
        except BaseException as error:
            self.failures.append(error)
        finally:
            Path(self._socket_path).unlink(missing_ok=True)


def _response(
    request: dict[str, JsonValue],
    outcome: RunnerTerminalOutcome,
) -> dict[str, JsonValue]:
    if outcome is RunnerTerminalOutcome.SUCCEEDED:
        return _success_response(request)
    schema_id = (
        GENERATE_REJECTED_SCHEMA_ID
        if outcome is RunnerTerminalOutcome.REQUEST_REJECTED
        else GENERATE_FAILED_SCHEMA_ID
    )
    return {
        "diagnostic": "scripted runner failure",
        "request_id": request["request_id"],
        "schema_id": schema_id,
    }


def _success_response(request: dict[str, JsonValue]) -> dict[str, JsonValue]:
    decode = request["decode"]
    assert type(decode) is dict
    candidate_count = decode["num_return_sequences"]
    assert type(candidate_count) is int
    return_token_ids = request["return_token_ids"]
    return_tokens = request["return_tokens"]
    assert type(return_token_ids) is bool
    assert type(return_tokens) is bool
    candidate: dict[str, JsonValue] = {"text": "C"}
    if return_token_ids:
        candidate["token_ids"] = [1]
    if return_tokens:
        candidate["tokens"] = ["C"]
    return {
        "branch": "nmr",
        "candidates": [candidate.copy() for _ in range(candidate_count)],
        "decode": decode,
        "model_input": request["model_input"],
        "request_id": request["request_id"],
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "seed": request["seed"],
    }


def _client_input() -> Client1HNmrInput:
    return Client1HNmrInput.from_json_dict(
        {
            "atom_counts": {"C": 2, "H": 6, "O": 1},
            "nmr": {
                "mhz": 400.0,
                "peaks": [
                    {
                        "integral": 3.0,
                        "j_vals": [7.0],
                        "multiplicity": "d",
                        "shift_hi": 1.1,
                        "shift_lo": 1.0,
                    }
                ],
                "solvent": "CDCl3",
            },
        }
    )


def _private_listener(socket_path: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Match the single-threaded production supervisor: the endpoint must be
    # born backend-only, because bind-then-chmod publishes a rejectable window.
    previous_umask = os.umask(0o177)
    try:
        listener.bind(socket_path)
    finally:
        os.umask(previous_umask)
    listener.listen(1)
    listener.settimeout(2)
    return listener


if __name__ == "__main__":
    unittest.main()
