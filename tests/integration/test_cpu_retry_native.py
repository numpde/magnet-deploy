"""Exercise CPU retry through the real native supervisor with synthetic workers."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from provider_core.runner import LOCK_NAME
from provider_core.result_verbosity import ResultVerbosity
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01_processor
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02_processor
from magnet_provider.interpreter import InterpretationResult
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import E01GenerationSucceeded
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import E01UnixRunnerBackend
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import GenerationSucceeded
from magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend import UnixRunnerBackend
from types import SimpleNamespace

_PEAK = {"shift_lo": 1.0, "shift_hi": 1.0, "integral": 1.0, "multiplicity": "s", "j_vals": []}
_STAGES = (
    SimpleNamespace(name="e01", backend=E01UnixRunnerBackend, succeeded=E01GenerationSucceeded, module=e01_processor, processor_type=e01_processor.E01AnalysisProcessor, parse=parse_e01_binding_config_v2,
        client_input=Client1HNmrInput.from_json_dict({"atom_counts": {"C": 1, "H": 4},
            "nmr": {"mhz": 400.0, "solvent": "CDCl3", "peaks": [_PEAK]}})),
    SimpleNamespace(name="e02", backend=UnixRunnerBackend, succeeded=GenerationSucceeded, module=e02_processor, processor_type=e02_processor.AnalysisProcessor, parse=parse_binding_config_v2,
        client_input=ClientNmrInput.from_json_dict({"atom_inventory": [
            {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 1},
            {"atomic_number": 1, "isotope": 0, "formal_charge": 0, "count": 4}],
            "nmr": {"1H": {"mhz": 400.0, "solvent": "CDCl3", "peaks": [_PEAK]},
                    "13C": {"mhz": 100.0, "solvent": "CDCl3", "peaks": [_PEAK]}}})),
)

async def _generate(backend, stage, report_condition=None):
    if report_condition is None:
        report_condition = SimpleNamespace(require_execution=lambda: None)
    return await backend.generate(
        client_input=stage.client_input, provider_attempt_key="recovery-attempt",
        result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
        report_condition=report_condition,
    )


_WORKER = r'''
import argparse, importlib, json, os, socket
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--root', required=True)
parser.add_argument('--stage', required=True)
parser.add_argument('--session-fd', type=int, required=True)
parser.add_argument('--lease-fd', type=int, required=True)
parser.add_argument('--operation', required=True)
args = parser.parse_args()
root = Path(args.root)
wire = importlib.import_module('magnet_runner_contracts.runner_' + args.stage + '.session')
science = socket.socket(fileno=args.session_fd)
wire.send_document(science, {'schema_id': wire.READY_SCHEMA_ID, 'device': 'cpu'})
request = wire.receive_document(science)
if request.get('schema_id') == wire.VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID:
    request = wire.validate_model_input_request(request)
    (root / ('validation-' + args.operation)).touch()
    wire.send_document(science, {'schema_id': wire.VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
        'request_id': request['request_id']})
    request = wire.receive_document(science)
request = wire.validate_generate_request(request)
records = sorted(root.glob('request-*.json'))
index = len(records)
old_process_absent = None
if index:
    old_pid = json.loads(records[0].read_text())['pid']
    try:
        os.kill(old_pid, 0)
    except ProcessLookupError:
        old_process_absent = True
    else:
        old_process_absent = False
lease = os.fstat(args.lease_fd)
(root / ('request-' + str(index) + '.json')).write_text(json.dumps({
    'operation': args.operation, 'pid': os.getpid(),
    'lock': [lease.st_dev, lease.st_ino], 'request': request,
    'old_process_absent': old_process_absent,
}))
if index == 0:
    wire.send_document(science, {'schema_id': wire.GENERATE_FAILED_SCHEMA_ID, 'failure_kind': 'model_operation',
        'request_id': request['request_id'], 'diagnostic': 'Synthetic model invocation failed.'})
    raise SystemExit(70)
wire.send_document(science, {'schema_id': wire.GENERATE_RESPONSE_SCHEMA_ID,
    'request_id': request['request_id'], 'result_json': '{"candidates":[]}'})
try:
    science.recv(1)
except OSError:
    pass
'''


@asynccontextmanager
async def _native_backend(stage, stage_name, *, max_retries=1):
    with tempfile.TemporaryDirectory(prefix="cpu-retry-native-") as directory:
        root = Path(directory)
        for name in ("scratch", "status"):
            (root / name).mkdir(mode=0o700)
        (root / LOCK_NAME).touch(mode=0o600)
        worker = root / "worker.py"
        worker.write_text(_WORKER)
        config_path = Path("/reviewed-root/models") / stage_name / "provider" / f"{stage.name}.toml.example"
        config = stage.parse(config_path.read_bytes().replace(b"max_retries = 0", f"max_retries = {max_retries}".encode("ascii")))
        backend = stage.backend(socket_path=str(root / "runner.sock"), startup_timeout=5,
                                request_timeout=3, max_retries=config.max_retries)
        output = (root / "supervisor.log").open("wb")
        supervisor = subprocess.Popen([
            sys.executable, "-I", "-B", "-m", "provider_core.runner",
            "--role", stage_name, "--socket", str(root / "runner.sock"),
            "--scratch", str(root / "scratch"), "--status-directory", str(root / "status"),
            "--owner-session-lifetime", "--startup-seconds", "2",
            "--terminate-seconds", "0.2", "--kill-seconds", "1", "--cleanup-seconds", "1",
            "--", sys.executable, "-I", "-B", str(worker), "--root", str(root), "--stage", stage_name,
        ], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
        try:
            await backend.ensure_ready()
            yield root, backend
        finally:
            try:
                await backend.aclose()
            finally:
                if supervisor.poll() is None:
                    supervisor.terminate()
                try:
                    await asyncio.to_thread(supervisor.wait, 3)
                except subprocess.TimeoutExpired:
                    supervisor.kill()
                    await asyncio.to_thread(supervisor.wait, 3)
                finally:
                    output.close()


class NativeCpuRetryTests(unittest.IsolatedAsyncioTestCase):
    async def _require_boundary(self, entered, task, label):
        waiter = asyncio.create_task(entered.wait())
        try:
            done, _ = await asyncio.wait(
                (task, waiter), timeout=5, return_when=asyncio.FIRST_COMPLETED,
            )
            if entered.is_set():
                return
            if task in done:
                if task.cancelled():
                    self.fail(f"{label}: the controller was cancelled before reaching the boundary.")
                failure = task.exception()
                cause = getattr(getattr(failure, "cause", None), "cause", None)
                self.fail(f"{label}: controller exited early: {failure!r}; underlying cause: {cause!r}")
            self.fail(f"{label}: controller remains active but did not reach the boundary in five seconds.")
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def test_same_attempt_retries_after_real_native_retirement(self):
        for stage, stage_name in zip(_STAGES, ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"), strict=True):
            with self.subTest(stage=stage.name):
                async with _native_backend(stage, stage_name) as (root, backend):
                    result = await _generate(backend, stage)
                    self.assertIs(type(result), stage.succeeded)
                    first, second = [json.loads((root / f"request-{i}.json").read_text()) for i in range(2)]
                    self.assertNotEqual(first["operation"], second["operation"])
                    self.assertNotEqual(first["pid"], second["pid"])
                    self.assertEqual(first["lock"], second["lock"])
                    self.assertIs(second["old_process_absent"], True)
                    self.assertEqual({k: v for k, v in first["request"].items() if k != "request_id"},
                                     {k: v for k, v in second["request"].items() if k != "request_id"})

    async def test_actual_controller_stop_during_retirement_forbids_retry(self):
        import magnet_provider.native_runner_boot_owner as native_owner
        from provider_core.controller import ControllerFailed
        from test_live_attempt_controller import _Scenario

        for stage, stage_name in zip(_STAGES, ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"), strict=True):
            with self.subTest(stage=stage.name), tempfile.TemporaryDirectory(prefix="retry-controller-") as directory:
                async with _native_backend(stage, stage_name) as (root, backend):
                    processor = stage.processor_type(interpreter_endpoints=SimpleNamespace(retry_seconds=0),
                        interpretation_timeout_seconds=1, generation_backend=backend)
                    import test_live_attempt_controller as live_fixture
                    scenario = _Scenario(directory)
                    scenario.processor = processor
                    from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
                    implementation = replace(scenario.lane.configured.implementation,
                        identity=AnalysisImplementationIdentity("fixture", processor.analysis_kind_ref),
                        result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES)
                    generation = replace(scenario.lane.authority.generation, analysis_kind_ref=processor.analysis_kind_ref)
                    scenario.lane = replace(scenario.lane, processor=processor,
                        configured=replace(scenario.lane.configured, implementation=implementation),
                        authority=replace(scenario.lane.authority, generation=generation,
                            result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES))
                    interpretation = InterpretationResult(stage.client_input, ResultVerbosity.MEDIUM,
                        "primary", "fixture-model", ("primary",))
                    async def interpreted_with_validation(_request, report_condition, *, retain_interpretation, retain_diagnostic_failure, wait_for_interpreter_retirement):
                        await processor._admit_model_input(stage.client_input, report_condition=report_condition)
                        return interpretation
                    processor._interpret_request = interpreted_with_validation
                    entered, release = asyncio.Event(), asyncio.Event()
                    original_retire = native_owner._retire_lifecycle
                    async def hold_retirement(control):
                        result = await original_retire(control)
                        entered.set()
                        await release.wait()
                        return result
                    with patch.object(native_owner, "_retire_lifecycle", side_effect=hold_retirement), patch.object(
                        live_fixture, "KIND", processor.analysis_kind_ref
                    ):
                        task = asyncio.create_task(scenario.run(kind=processor.analysis_kind_ref))
                        try:
                            await self._require_boundary(entered, task, "First runner retirement")
                            scenario.controllers[0].request_stop()
                            release.set()
                            with self.assertRaises(ControllerFailed):
                                await asyncio.wait_for(task, 3)
                            self.assertTrue((root / "request-0.json").exists())
                            self.assertFalse((root / "request-1.json").exists())
                        finally:
                            release.set()
                            if not task.done():
                                task.cancel()
                                await asyncio.gather(task, return_exceptions=True)

    async def test_actual_controller_allows_one_verified_native_retry(self):
        from magnet_provider.controller import SelectedJobDisposition
        from test_live_attempt_controller import _Scenario

        for stage, stage_name in zip(_STAGES, ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"), strict=True):
            with self.subTest(stage=stage.name), tempfile.TemporaryDirectory(prefix="retry-controller-success-") as directory:
                async with _native_backend(stage, stage_name) as (root, backend):
                    processor = stage.processor_type(interpreter_endpoints=SimpleNamespace(retry_seconds=0),
                        interpretation_timeout_seconds=1, generation_backend=backend)
                    import test_live_attempt_controller as live_fixture
                    scenario = _Scenario(directory)
                    scenario.processor = processor
                    from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
                    implementation = replace(scenario.lane.configured.implementation,
                        identity=AnalysisImplementationIdentity("fixture", processor.analysis_kind_ref),
                        result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES)
                    generation = replace(scenario.lane.authority.generation, analysis_kind_ref=processor.analysis_kind_ref)
                    scenario.lane = replace(scenario.lane, processor=processor,
                        configured=replace(scenario.lane.configured, implementation=implementation),
                        authority=replace(scenario.lane.authority, generation=generation,
                            result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES))
                    interpretation = InterpretationResult(stage.client_input, ResultVerbosity.MEDIUM,
                        "primary", "fixture-model", ("primary",))
                    async def interpreted_with_validation(_request, report_condition, *, retain_interpretation, retain_diagnostic_failure, wait_for_interpreter_retirement):
                        await processor._admit_model_input(stage.client_input, report_condition=report_condition)
                        return interpretation
                    processor._interpret_request = interpreted_with_validation
                    with patch.object(live_fixture, "KIND", processor.analysis_kind_ref):
                        disposition = await asyncio.wait_for(scenario.run(kind=processor.analysis_kind_ref), 10)
                    self.assertIs(disposition, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                    self.assertEqual(len(list(root.glob("validation-*"))), 1)
                    self.assertTrue((root / "request-0.json").exists())
                    self.assertTrue((root / "request-1.json").exists())
                    self.assertEqual(len(scenario.deliveries[0]._transport.requests), 1)

    async def test_received_execution_failure_reaches_controller_without_publication(self):
        import os
        import test_live_attempt_controller as live_fixture
        from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
        from magnet_provider.diagnostic_text import core_failure_diagnostic
        from magnet_provider.runner_session import RunnerExecutionFailed
        from provider_core.controller import ControllerFailed
        from test_live_attempt_controller import _Scenario

        for stage, stage_name in zip(_STAGES, ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"), strict=True):
            with self.subTest(stage=stage.name), tempfile.TemporaryDirectory(prefix="execution-controller-") as directory:
                async with _native_backend(stage, stage_name, max_retries=0) as (root, backend):
                    processor = stage.processor_type(interpreter_endpoints=SimpleNamespace(retry_seconds=0),
                        interpretation_timeout_seconds=1, generation_backend=backend)
                    scenario = _Scenario(directory)
                    scenario.processor = processor
                    implementation = replace(scenario.lane.configured.implementation,
                        identity=AnalysisImplementationIdentity("fixture", processor.analysis_kind_ref),
                        result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES)
                    generation = replace(scenario.lane.authority.generation, analysis_kind_ref=processor.analysis_kind_ref)
                    scenario.lane = replace(scenario.lane, processor=processor,
                        configured=replace(scenario.lane.configured, implementation=implementation),
                        authority=replace(scenario.lane.authority, generation=generation,
                            result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES))
                    interpretation = InterpretationResult(stage.client_input, ResultVerbosity.MEDIUM,
                        "primary", "fixture-model", ("primary",))

                    async def interpreted_with_validation(_request, report_condition, *, retain_interpretation, retain_diagnostic_failure, wait_for_interpreter_retirement):
                        await processor._admit_model_input(stage.client_input, report_condition=report_condition)
                        return interpretation

                    processor._interpret_request = interpreted_with_validation
                    observed = []
                    create_session = processor.create_session

                    def observe_session(**settings):
                        session = create_session(**settings)
                        execute = session.execute

                        async def observe_execution(*args, **kwargs):
                            try:
                                return await execute(*args, **kwargs)
                            except RunnerExecutionFailed as error:
                                observed.append(error)
                                raise

                        session.execute = observe_execution
                        return session

                    processor.create_session = observe_session
                    with patch.object(live_fixture, "KIND", processor.analysis_kind_ref):
                        with self.assertRaises(ControllerFailed) as caught:
                            await asyncio.wait_for(scenario.run(kind=processor.analysis_kind_ref), 10)
                    controller, = scenario.controllers
                    original, = observed
                    self.assertIs(caught.exception, controller.last_failure)
                    self.assertIs(original, caught.exception.cause.cause)
                    self.assertEqual("Synthetic model invocation failed.", original.diagnostic)
                    self.assertIsNone(original.__cause__)
                    self.assertTrue(controller.shutdown_ready)
                    self.assertEqual((controller,), scenario.claims.live_owners())
                    self.assertEqual([], scenario.deliveries[0]._transport.requests)
                    self.assertEqual(1, len(list(root.glob("validation-*"))))
                    self.assertEqual(1, len(list(root.glob("request-*.json"))))
                    request = json.loads((root / "request-0.json").read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(request["pid"], 0)
                    self.assertIn("Synthetic model invocation failed.", core_failure_diagnostic(original))

    async def test_actual_controller_stop_before_preparation_validation_prevents_submission(self):
        from provider_core.controller import ControllerFailed
        from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
        from test_live_attempt_controller import _Scenario
        import test_live_attempt_controller as live_fixture

        for stage, stage_name in zip(_STAGES, ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"), strict=True):
            with self.subTest(stage=stage.name), tempfile.TemporaryDirectory(prefix="validation-controller-") as directory:
                async with _native_backend(stage, stage_name) as (root, backend):
                    processor = stage.processor_type(interpreter_endpoints=SimpleNamespace(retry_seconds=0),
                        interpretation_timeout_seconds=1, generation_backend=backend)
                    scenario = _Scenario(directory)
                    scenario.processor = processor
                    implementation = replace(scenario.lane.configured.implementation,
                        identity=AnalysisImplementationIdentity("fixture", processor.analysis_kind_ref),
                        result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES)
                    generation = replace(scenario.lane.authority.generation, analysis_kind_ref=processor.analysis_kind_ref)
                    scenario.lane = replace(scenario.lane, processor=processor,
                        configured=replace(scenario.lane.configured, implementation=implementation),
                        authority=replace(scenario.lane.authority, generation=generation,
                            result_schema_id=stage.module.RESULT_SCHEMA_ID, maximum_result_bytes=stage.module.MAX_RESULT_BYTES))
                    entered, release = asyncio.Event(), asyncio.Event()
                    async def interpret_with_validation(_request, report_condition, *, retain_interpretation, retain_diagnostic_failure, wait_for_interpreter_retirement):
                        entered.set()
                        await release.wait()
                        await processor._admit_model_input(stage.client_input, report_condition=report_condition)
                        return InterpretationResult(stage.client_input, ResultVerbosity.MEDIUM,
                            "primary", "fixture-model", ("primary",))
                    processor._interpret_request = interpret_with_validation
                    with patch.object(live_fixture, "KIND", processor.analysis_kind_ref):
                        task = asyncio.create_task(scenario.run(kind=processor.analysis_kind_ref))
                        try:
                            await self._require_boundary(entered, task, "Preparation validation")
                            release.set()
                            scenario.controllers[0].request_stop()
                            with self.assertRaises(ControllerFailed):
                                await asyncio.wait_for(task, 3)
                            self.assertEqual(list(root.glob("validation-*")), [])
                            self.assertEqual(list(root.glob("request-*.json")), [])
                        finally:
                            release.set()
                            if not task.done():
                                task.cancel()
                                await asyncio.gather(task, return_exceptions=True)
