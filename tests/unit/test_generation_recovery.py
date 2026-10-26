"""Exercise bounded E01/E02 generation replay across real private runner streams."""

from __future__ import annotations

from provider_core.result_verbosity import ResultVerbosity

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import ModuleType
import unittest
from unittest.mock import patch

import magnet_provider.runner_session as runner_session
from provider_core.runner import LOCK_NAME
from native_runner_fixture import scripted_native_sessions

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.runner_session import RunnerSessionClosed, RunnerSessionError
from magnet_provider_bindings.e_01_jvae_nmrexp import generation_backend as e01_results
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import E01UnixRunnerBackend
from magnet_provider_bindings.e_02_ch_nmrexp import generation_backend as e02_results
from magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend import UnixRunnerBackend
from magnet_runner_contracts.runner_e_01_jvae_nmrexp import session as e01_wire
from magnet_runner_contracts.runner_e_02_ch_nmrexp import session as e02_wire


@dataclass(frozen=True)
class _Stage:
    name: str
    backend: type
    wire: ModuleType
    client_input: object
    succeeded: type
    failed: type
    indeterminate: type[Exception]


_PEAK = {
    "shift_lo": 1.0, "shift_hi": 1.0, "integral": 1.0,
    "multiplicity": "s", "j_vals": [],
}
_STAGES = (
    _Stage(
        "e01", E01UnixRunnerBackend, e01_wire,
        Client1HNmrInput.from_json_dict({
            "atom_counts": {"C": 1, "H": 4},
            "nmr": {"mhz": 400.0, "solvent": "CDCl3", "peaks": [_PEAK]},
        }),
        e01_results.E01GenerationSucceeded, e01_results.E01GenerationFailed,
        e01_results.E01GenerationIndeterminate,
    ),
    _Stage(
        "e02", UnixRunnerBackend, e02_wire,
        ClientNmrInput.from_json_dict({
            "atom_inventory": [
                {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 1},
                {"atomic_number": 1, "isotope": 0, "formal_charge": 0, "count": 4},
            ],
            "nmr": {
                "1H": {"mhz": 400.0, "solvent": "CDCl3", "peaks": [_PEAK]},
                "13C": {"mhz": 100.0, "solvent": "CDCl3", "peaks": [_PEAK]},
            },
        }),
        e02_results.GenerationSucceeded, e02_results.GenerationExecutionFailed,
        e02_results.GenerationIndeterminate,
    ),
)


class GenerationRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_replay_preserves_generation_payload_and_waits_for_retirement(self):
        for stage in _STAGES:
            for interruption in ("failure", "disconnect", "truncated", "timeout"):
                with self.subTest(stage=stage.name, interruption=interruption):
                    async with _running(stage, (("success", interruption), ("success",))) as (backend, server):
                        # Earlier work advances the first boot's correlation ID.
                        await _generate(backend, stage)
                        with self.assertLogs("magnet_provider.provider_event_logging", level="WARNING") as logs:
                            result = await _generate(backend, stage)
                        self.assertIs(type(result), stage.succeeded)
                        self.assertEqual(len(logs.output), 1)
                        self.assertIn("runner_generation_retry_started", logs.output[0])
                        self.assertIn("recovery-attempt", logs.output[0])
                        self.assertIn(
                            "execution_failed" if interruption == "failure" else "response_unconfirmed",
                            logs.output[0],
                        )
                        if interruption == "failure":
                            self.assertIn("private-worker-marker", logs.output[0])
                        else:
                            self.assertNotIn("private-worker-marker", logs.output[0])
                            self.assertIn("RunnerRequestIndeterminate", logs.output[0])
                            if interruption == "disconnect":
                                self.assertIn("RunnerSessionClosed", logs.output[0])
                            elif interruption == "truncated":
                                self.assertIn("_RunnerSessionTruncated", logs.output[0])
                        self.assertEqual(result.canonical_result, b'{"candidates":[{"smiles":"C","log_probability":-1.25}]}')
                        self.assertEqual(len(server.requests), 3)
                        first, replay = server.requests[1:]
                        self.assertEqual((first["request_id"], replay["request_id"]), (2, 1))
                        self.assertEqual(
                            {key: value for key, value in first.items() if key != "request_id"},
                            {key: value for key, value in replay.items() if key != "request_id"},
                        )
                        self.assertLess(server.lifecycle.index("retired:0"), server.lifecycle.index("ready:1"))

    async def test_recovered_failure_diagnostic_is_redacted_and_bounded_in_operator_event(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("failure",), ("success",))) as (backend, server):
                    server.failure_diagnostic = "Allocator failed; api_key=retry-secret\n" + "\t" * 980
                    with self.assertLogs("magnet_provider.provider_event_logging", level="WARNING") as logs:
                        result = await _generate(backend, stage)
                    self.assertIs(type(result), stage.succeeded)
                    self.assertEqual(len(logs.output), 1)
                    message = logs.output[0]
                    self.assertIn("recovery-attempt", message)
                    self.assertIn("Allocator failed", message)
                    self.assertIn("[redacted]", message)
                    self.assertIn("[truncated]", message)
                    self.assertNotIn("retry-secret", message)
                    self.assertNotIn("\n", message)
                    self.assertNotIn("\t", message)
                    self.assertLess(len(message), 2200)
                    self.assertEqual(len(server.requests), 2)

    async def test_recovered_io_event_preserves_standard_cause_without_private_message_or_path(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("disconnect",), ("success",))) as (backend, server):
                    receive = runner_session._receive_runner_document
                    pending_failure = OSError(errno.ECONNRESET, "private-cause-message", "/private/recovery-socket")

                    def receive_after_one_failure(*args, **kwargs):
                        nonlocal pending_failure
                        if pending_failure is not None:
                            failure, pending_failure = pending_failure, None
                            raise failure
                        return receive(*args, **kwargs)

                    with patch.object(runner_session, "_receive_runner_document", side_effect=receive_after_one_failure):
                        with self.assertLogs("magnet_provider.provider_event_logging", level="WARNING") as logs:
                            result = await _generate(backend, stage)
                    self.assertIs(type(result), stage.succeeded)
                    self.assertEqual(len(server.requests), 2)
                    self.assertEqual(result.canonical_result, b'{"candidates":[{"smiles":"C","log_probability":-1.25}]}')
                    self.assertEqual(len(logs.output), 1)
                    message = logs.output[0]
                    self.assertIn("response_unconfirmed", message)
                    self.assertIn("ECONNRESET", message)
                    self.assertIn(os.strerror(errno.ECONNRESET), message)
                    self.assertIn("ConnectionResetError", message)
                    self.assertNotIn("private-cause-message", message)
                    self.assertNotIn("/private/recovery-socket", message)

    async def test_verbosity_reaches_each_worker_without_changing_scientific_request(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("success", "success", "success"),)) as (backend, server):
                    for level in ResultVerbosity:
                        result = await _generate(backend, stage, verbosity=level)
                        self.assertIs(type(result), stage.succeeded)
                    self.assertEqual([r["verbosity"] for r in server.requests], ["low", "medium", "max"])
                    requests = [{k: v for k, v in r.items() if k not in ("request_id", "verbosity")} for r in server.requests]
                    self.assertEqual(requests, [requests[0]] * 3)

    async def test_no_third_execution_after_second_failure_or_lost_reply(self):
        for stage in _STAGES:
            for second in ("failure", "disconnect", "timeout"):
                with self.subTest(stage=stage.name, second=second):
                    async with _running(stage, (("failure",), (second,))) as (backend, server):
                        if second == "failure":
                            result = await _generate(backend, stage)
                            self.assertIs(type(result), stage.failed)
                        else:
                            with self.assertRaises(stage.indeterminate):
                                await _generate(backend, stage)
                        self.assertEqual(len(server.requests), 2)

    async def test_restart_deadline_preserves_known_failure_or_uncertainty(self):
        for stage in _STAGES:
            for first in ("failure", "disconnect"):
                with self.subTest(stage=stage.name, first=first):
                    async with _running(stage, ((first,),)) as (backend, server):
                        if first == "failure":
                            result = await _generate(backend, stage)
                            self.assertIs(type(result), stage.failed)
                            self.assertIn("private-worker-marker", result.diagnostic)
                        else:
                            with self.assertRaises(stage.indeterminate) as raised:
                                await _generate(backend, stage)
                            self.assertIsInstance(raised.exception.__cause__, TimeoutError)
                        self.assertEqual(len(server.requests), 1)

    async def test_rejections_and_protocol_faults_do_not_replay(self):
        for stage in _STAGES:
            for first in ("rejected", "input_rejected", "invalid"):
                with self.subTest(stage=stage.name, first=first):
                    async with _running(stage, ((first,),)) as (backend, server):
                        with self.assertNoLogs("magnet_provider.provider_event_logging", level="WARNING"):
                            if first == "invalid":
                                with self.assertRaises(RunnerSessionError):
                                    await _generate(backend, stage)
                            else:
                                await _generate(backend, stage)
                        self.assertEqual(len(server.requests), 1)

    async def test_result_too_large_is_terminal_and_next_request_reuses_boot(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("too_large", "success"),)) as (backend, server):
                    with self.assertNoLogs("magnet_provider.provider_event_logging", level="WARNING"):
                        result = await _generate(backend, stage)
                    self.assertEqual(type(result).__name__, "E01GenerationTooLarge" if stage.name == "e01" else "GenerationTooLarge")
                    success = await _generate(backend, stage)
                    self.assertIs(type(success), stage.succeeded)
                    self.assertEqual([r["request_id"] for r in server.requests], [1, 2])
                    self.assertEqual(server.lifecycle, ["ready:0"])

    async def test_cancellation_and_close_do_not_reopen_the_runner(self):
        for stage in _STAGES:
            for stop in ("cancel", "close"):
                with self.subTest(stage=stage.name, stop=stop):
                    async with _running(stage, (("timeout",),), request_timeout=10) as (backend, server):
                        generation = asyncio.create_task(_generate(backend, stage))
                        self.assertTrue(await asyncio.to_thread(server.request_received.wait, 2))
                        if stop == "cancel":
                            generation.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await generation
                        else:
                            await backend.aclose()
                            with self.assertRaises(stage.indeterminate):
                                await generation
                        self.assertEqual(len(server.requests), 1)

    async def test_cancellation_interrupts_replacement_readiness(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("disconnect",),), startup_timeout=10) as (backend, server):
                    generation = asyncio.create_task(_generate(backend, stage))
                    self.assertTrue(await asyncio.to_thread(server.stopped.wait, 2))
                    # Wait for the actual owner to enter bounded replacement startup.
                    async with asyncio.timeout(2):
                        while len(server.sdk_sessions) < 2 or not server.sdk_sessions[-1].connecting.is_set():
                            await asyncio.sleep(0)
                    generation.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(generation, 2)
                    self.assertEqual(len(server.requests), 1)


async def _generate(backend, stage, *, verbosity=ResultVerbosity.MAX):
    return await backend.generate(
        result_context={}, maximum_result_bytes=786432, verbosity=verbosity,
        client_input=stage.client_input,
        provider_attempt_key="recovery-attempt",
    )


@asynccontextmanager
async def _running(stage, boots, *, startup_timeout=0.4, request_timeout=0.2):
    with tempfile.TemporaryDirectory() as directory, scripted_native_sessions() as sessions:
        (Path(directory) / LOCK_NAME).touch(mode=0o600)
        path = str(Path(directory) / "runner.sock")
        server = _Boots(path, stage, boots)
        server.sdk_sessions = sessions
        server.thread.start()
        backend = stage.backend(
            socket_path=path,
            startup_timeout=startup_timeout,
            request_timeout=request_timeout,
        )
        try:
            if not await asyncio.to_thread(server.published.wait, 2):
                raise AssertionError("test runner did not publish its endpoint")
            await backend.ensure_ready()
            yield backend, server
        finally:
            await backend.aclose()
            await asyncio.to_thread(server.thread.join, 2)
            if server.thread.is_alive():
                raise AssertionError("test runner did not stop after owner close")
            if server.errors:
                raise server.errors[0]


class _Boots:
    def __init__(self, path, stage, boots):
        self.path, self.stage, self.boots = path, stage, boots
        self.published = threading.Event()
        self.request_received = threading.Event()
        self.stopped = threading.Event()
        self.requests = []
        self.failure_diagnostic = "private-worker-marker"
        self.lifecycle = []
        self.errors = []
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def serve(self):
        wire = self.stage.wire
        try:
            for boot, outcomes in enumerate(self.boots):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                    previous_umask = os.umask(0o177)
                    try:
                        listener.bind(self.path)
                    finally:
                        os.umask(previous_umask)
                    listener.listen(1)
                    listener.settimeout(2)
                    self.published.set()
                    connection, _ = listener.accept()
                Path(self.path).unlink()
                with connection:
                    connection.settimeout(2)
                    wire.send_document(connection, {"schema_id": wire.READY_SCHEMA_ID})
                    self.lifecycle.append(f"ready:{boot}")
                    for outcome in outcomes:
                        request = wire.validate_generate_request(wire.receive_document(connection))
                        self.requests.append(request)
                        self.request_received.set()
                        if outcome == "disconnect":
                            break
                        if outcome == "truncated":
                            connection.sendall(b"\x00")
                            break
                        if outcome == "timeout":
                            if connection.recv(1) != b"":
                                raise AssertionError("old session received another request")
                            break
                        wire.send_document(connection, self.response(request, outcome))
                    else:
                        # Classified failure must be retired by the provider
                        # before the replacement endpoint becomes available.
                        try:
                            wire.receive_document(connection)
                        except RunnerSessionClosed:
                            pass
                        else:
                            raise AssertionError("old session received another request")
                self.lifecycle.append(f"retired:{boot}")
        except BaseException as error:
            self.errors.append(error)
        finally:
            Path(self.path).unlink(missing_ok=True)
            self.stopped.set()

    def response(self, request, outcome):
        wire = self.stage.wire
        if outcome == "invalid":
            return {"schema_id": "invalid"}
        if outcome == "too_large":
            return {"schema_id": wire.GENERATE_RESULT_TOO_LARGE_SCHEMA_ID, "request_id": request["request_id"]}
        if outcome != "success":
            schema = {
                "failure": wire.GENERATE_FAILED_SCHEMA_ID,
                "rejected": wire.GENERATE_REJECTED_SCHEMA_ID,
                "input_rejected": wire.MODEL_INPUT_REJECTED_SCHEMA_ID,
            }[outcome]
            return {
                "schema_id": schema, "request_id": request["request_id"],
                "diagnostic": self.failure_diagnostic,
            }
        return {
            "schema_id": wire.GENERATE_RESPONSE_SCHEMA_ID,
            "request_id": request["request_id"],
            "result_json": '{"candidates":[{"smiles":"C","log_probability":-1.25}]}',
        }
