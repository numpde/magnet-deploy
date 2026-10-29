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
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import magnet_provider.runner_session as runner_session
from provider_core.runner import LOCK_NAME
from native_runner_fixture import scripted_native_sessions

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.runner_session import RunnerPriorFailure, RunnerRequestIndeterminate, RunnerSessionClosed, RunnerSessionError
from magnet_provider.diagnostic_text import core_failure_diagnostic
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
    def test_retry_count_must_be_supplied_and_bounded(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                with self.assertRaises(TypeError):
                    stage.backend(socket_path="/tmp/unused", startup_timeout=1, request_timeout=1)
                for count in (-1, 2, True, "1"):
                    with self.subTest(count=count), self.assertRaises(ValueError):
                        stage.backend(socket_path="/tmp/unused", startup_timeout=1, request_timeout=1, max_retries=count)

    async def test_single_execution_keeps_known_failure_and_uncertainty_distinct(self):
        for stage in _STAGES:
            for first in ("failure", "disconnect", "truncated", "timeout"):
                with self.subTest(stage=stage.name, first=first):
                    async with _running(stage, ((first,),)) as (backend, server):
                        if first == "failure":
                            result = await _generate(backend, stage)
                            self.assertIs(type(result), stage.failed)
                        else:
                            with self.assertRaises(stage.indeterminate):
                                await _generate(backend, stage)
                        self.assertEqual(len(server.requests), 1)
                        self.assertNotIn("ready:1", server.lifecycle)




    async def test_zero_retry_keeps_loaded_cuda_available(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("success",),), max_retries=0, device="cuda") as (backend, server):
                    self.assertIs(type(await _generate(backend, stage)), stage.succeeded)
                    self.assertEqual(len(server.requests), 1)

    async def test_positive_retry_rejects_loaded_cuda_during_ready(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                with self.assertRaisesRegex(RunnerSessionError, "scientific retry requires a CPU runner") as caught:
                    async with _running(stage, (("success",),), max_retries=1, device="cuda"):
                        self.fail("CUDA runner was admitted for a positive retry policy")
                self.assertIn("scientific retry requires a CPU runner", core_failure_diagnostic(caught.exception))

    async def test_permission_withdrawn_during_retirement_prevents_second_dispatch(self):
        import magnet_provider.native_runner_boot_owner as native_owner

        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                entered, release = asyncio.Event(), asyncio.Event()
                original_retire = native_owner._retire_lifecycle
                stopped = False
                def require_execution():
                    if stopped:
                        raise RuntimeError("Attempt permission withdrawn")
                async def hold_retirement(control):
                    result = await original_retire(control)
                    entered.set()
                    await release.wait()
                    return result
                async with _running(stage, (("model_failure",),), max_retries=1) as (backend, server):
                    event_path = f"{stage.backend.__module__}.RunnerGenerationRetryStarted"
                    with patch.object(native_owner, "_retire_lifecycle", side_effect=hold_retirement), patch(event_path) as retry_event:
                        task = asyncio.create_task(_generate(backend, stage, report_condition=SimpleNamespace(require_execution=require_execution)))
                        try:
                            await asyncio.wait_for(entered.wait(), 2)
                            stopped = True
                        finally:
                            release.set()
                        with self.assertRaisesRegex(RuntimeError, "permission withdrawn") as caught:
                            await asyncio.wait_for(task, 2)
                        self.assertIsInstance(caught.exception.__cause__, RunnerPriorFailure)
                        self.assertIs(type(caught.exception.__cause__.result), stage.failed)
                        self.assertEqual(caught.exception.__cause__.result.diagnostic, server.failure_diagnostic)
                        retry_event.assert_not_called()
                    self.assertEqual(len(server.requests), 1)

    async def test_positive_policy_does_not_retry_broad_failure_or_unconfirmed_first_response(self):
        for stage in _STAGES:
            for first in ("failure", "disconnect", "truncated"):
                with self.subTest(stage=stage.name, first=first):
                    async with _running(stage, ((first,),), max_retries=1) as (backend, server):
                        if first == "failure":
                            self.assertIs(type(await _generate(backend, stage)), stage.failed)
                        else:
                            with self.assertRaises(stage.indeterminate):
                                await _generate(backend, stage)
                        self.assertEqual(len(server.requests), 1)

    async def test_stop_after_second_submission_keeps_its_outcome_unconfirmed(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                stopped = False
                def require_execution():
                    if stopped:
                        raise RuntimeError("Attempt permission withdrawn")
                async with _running(stage, (("model_failure",), ("timeout",)), max_retries=1) as (backend, server):
                    task = asyncio.create_task(_generate(backend, stage, report_condition=SimpleNamespace(require_execution=require_execution)))
                    try:
                        async with asyncio.timeout(2):
                            while len(server.requests) < 2:
                                await asyncio.sleep(0.001)
                        stopped = True
                        with self.assertRaises(stage.indeterminate) as caught:
                            await asyncio.wait_for(task, 2)
                        self.assertIsInstance(caught.exception.__cause__, RunnerRequestIndeterminate)
                        self.assertEqual(len(server.requests), 2)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)

    async def test_failed_first_retirement_keeps_the_returned_model_failure(self):
        import magnet_provider.native_runner_boot_owner as native_owner

        for stage in _STAGES:
            for count in (0, 1):
                with self.subTest(stage=stage.name, max_retries=count):
                    cleanup_failure = OSError("authored native cleanup failure")
                    original_retire = native_owner._retire_lifecycle
                    async def fail_after_retire(control):
                        await original_retire(control)
                        raise cleanup_failure
                    async with _running(stage, (("model_failure",),), max_retries=count, expect_cleanup_failure=True) as (backend, server):
                        with patch.object(native_owner, "_retire_lifecycle", side_effect=fail_after_retire):
                            with self.assertRaises(Exception) as caught:
                                await _generate(backend, stage)
                        pending = [caught.exception]
                        seen, evidence = set(), []
                        while pending:
                            item = pending.pop()
                            if item is None or id(item) in seen:
                                continue
                            seen.add(id(item))
                            evidence.append(item)
                            pending.extend((item.__cause__, item.__context__))
                            if isinstance(item, BaseExceptionGroup):
                                pending.extend(item.exceptions)
                        prior = next(item for item in evidence if isinstance(item, RunnerPriorFailure))
                        self.assertIs(type(prior.result), stage.failed)
                        self.assertEqual(prior.result.diagnostic, server.failure_diagnostic)
                        self.assertIn(cleanup_failure, evidence)
                        self.assertEqual(len(server.requests), 1)

    async def test_cancellation_during_replacement_keeps_first_failure(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                waiting = asyncio.Event()
                never = asyncio.Event()
                async def hold_replacement():
                    waiting.set()
                    await never.wait()
                async with _running(stage, (("model_failure",),), max_retries=1) as (backend, server):
                    with patch.object(backend._owner, "ensure_ready", side_effect=hold_replacement):
                        task = asyncio.create_task(_generate(backend, stage))
                        await asyncio.wait_for(waiting.wait(), 2)
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await task
                    self.assertIsInstance(caught.exception.__cause__, RunnerPriorFailure)
                    self.assertIs(type(caught.exception.__cause__.result), stage.failed)
                    self.assertEqual(caught.exception.__cause__.result.diagnostic, server.failure_diagnostic)
                    self.assertEqual(len(server.requests), 1)

    async def test_second_unconfirmed_response_retains_first_known_failure(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("model_failure",), ("disconnect",)), max_retries=1) as (backend, server):
                    with self.assertRaises(stage.indeterminate) as caught:
                        await _generate(backend, stage)
                    second = caught.exception.__cause__
                    self.assertIsInstance(second, RunnerRequestIndeterminate)
                    evidence = second.__cause__
                    self.assertIsInstance(evidence, BaseExceptionGroup)
                    first, transport = evidence.exceptions
                    self.assertIsInstance(first, RunnerPriorFailure)
                    self.assertIs(type(first.result), stage.failed)
                    self.assertEqual(first.result.diagnostic, server.failure_diagnostic)
                    self.assertIsInstance(transport, RunnerSessionClosed)
                    self.assertEqual(len(server.requests), 2)

    async def test_retry_diagnostic_failure_retains_first_without_second_dispatch(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                failure = OSError("private logger failure")
                async with _running(stage, (("model_failure",),), max_retries=1) as (backend, server):
                    with patch("magnet_provider.provider_event_logging.ProviderEventLogging.emit", side_effect=failure):
                        with self.assertRaises(OSError) as caught:
                            await _generate(backend, stage)
                    self.assertIs(caught.exception, failure)
                    self.assertIsInstance(failure.__cause__, RunnerPriorFailure)
                    self.assertIs(type(failure.__cause__.result), stage.failed)
                    self.assertNotIn(server.failure_diagnostic, str(failure.__cause__))
                    rendered = core_failure_diagnostic(failure)
                    self.assertIn("first runner operation returned a known failure", rendered)
                    self.assertNotIn(server.failure_diagnostic, rendered)
                    self.assertNotIn("private logger failure", rendered)
                    self.assertEqual(len(server.requests), 1)

    async def test_one_configured_retry_follows_retirement_and_keeps_request(self):
        for stage in _STAGES:
            with self.subTest(stage=stage.name):
                async with _running(stage, (("model_failure",), ("success",)), max_retries=1) as (backend, server):
                    result = await _generate(backend, stage)
                    self.assertIs(type(result), stage.succeeded)
                    self.assertEqual(len(server.requests), 2)
                    self.assertEqual(
                        [{k: v for k, v in request.items() if k != "request_id"} for request in server.requests],
                        [{k: v for k, v in server.requests[0].items() if k != "request_id"}] * 2,
                    )
                    self.assertLess(server.lifecycle.index("retired:0"), server.lifecycle.index("ready:1"))
                    self.assertIsNotNone(server.sdk_sessions[0].retirement)
                    self.assertTrue(server.sdk_sessions[0].retirement.scratch_released)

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



async def _generate(backend, stage, *, verbosity=ResultVerbosity.MAX, report_condition=None):
    return await backend.generate(
        result_context={}, maximum_result_bytes=786432, verbosity=verbosity,
        client_input=stage.client_input,
        provider_attempt_key="recovery-attempt",
        report_condition=report_condition or SimpleNamespace(require_execution=lambda: None),
    )


@asynccontextmanager
async def _running(stage, boots, *, startup_timeout=0.4, request_timeout=0.2, max_retries=0, device="cpu", expect_cleanup_failure=False):
    with tempfile.TemporaryDirectory() as directory, scripted_native_sessions() as sessions:
        (Path(directory) / LOCK_NAME).touch(mode=0o600)
        path = str(Path(directory) / "runner.sock")
        server = _Boots(path, stage, boots, device=device, ready_refused=max_retries > 0 and device != "cpu")
        server.sdk_sessions = sessions
        backend = stage.backend(
            socket_path=path,
            startup_timeout=startup_timeout,
            request_timeout=request_timeout,
            max_retries=max_retries,
        )
        server.thread.start()
        try:
            if not await asyncio.to_thread(server.published.wait, 2):
                raise AssertionError("test runner did not publish its endpoint")
            await backend.ensure_ready()
            yield backend, server
        finally:
            try:
                await backend.aclose()
            except Exception:
                if not expect_cleanup_failure:
                    raise
            else:
                if expect_cleanup_failure:
                    raise AssertionError("Expected the original cleanup failure to remain owned.")
            await asyncio.to_thread(server.thread.join, 2)
            if server.thread.is_alive():
                raise AssertionError("test runner did not stop after owner close")
            if server.errors:
                raise server.errors[0]


class _Boots:
    def __init__(self, path, stage, boots, *, device="cpu", ready_refused=False):
        self.path, self.stage, self.boots = path, stage, boots
        self.device, self.ready_refused = device, ready_refused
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
                    wire.send_document(connection, {"schema_id": wire.READY_SCHEMA_ID, "device": self.device})
                    self.lifecycle.append(f"ready:{boot}")
                    for outcome in outcomes:
                        try:
                            request = wire.validate_generate_request(wire.receive_document(connection))
                        except RunnerSessionClosed:
                            if self.ready_refused:
                                return
                            raise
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
                "model_failure": wire.GENERATE_FAILED_SCHEMA_ID,
                "rejected": wire.GENERATE_REJECTED_SCHEMA_ID,
                "input_rejected": wire.MODEL_INPUT_REJECTED_SCHEMA_ID,
            }[outcome]
            response = {
                "schema_id": schema, "request_id": request["request_id"],
                "diagnostic": self.failure_diagnostic,
            }
            if outcome in ("failure", "model_failure"):
                response["failure_kind"] = "model_operation" if outcome == "model_failure" else "other"
            return response
        return {
            "schema_id": wire.GENERATE_RESPONSE_SCHEMA_ID,
            "request_id": request["request_id"],
            "result_json": '{"candidates":[{"smiles":"C","log_probability":-1.25}]}',
        }
