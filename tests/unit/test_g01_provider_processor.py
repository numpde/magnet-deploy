"""Exercise installed G01 Job adaptation over real scripted socket frames.

These peers supply synthetic results, not chemistry or checkpoint inference.
The maintained runtime checker uses the same processor with the real worker.
"""

from interpreter_endpoint_fixture import authored_endpoints

import asyncio
from dataclasses import replace
from hashlib import sha256
from importlib import metadata
from importlib.resources import files
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import tempfile
import time
from provider_core.runner import LOCK_NAME
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.analysis import AnalysisFailure, AnalysisSuccess
from provider_core.adapters.nmr.v1.attempt_request import start_body
from magnet_provider.analysis_contract import AnalysisOutcomeUnresolved
from test_g01_embedded_live_sessions import _admission, _authority
from magnet_provider_bindings.g_01_nmr_forward.analysis_failure_policy import POLICY_PATH, parse_analysis_failure_policy
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.interpreter import InterpreterProtocolError, InterpreterUnavailable, InterpreterUnavailableReason
from provider_core.runner_session import Retirement

from magnet_provider.runner_session import (
    RunnerSessionClosed, RunnerSessionError, abandon_runner_socket,
)
from magnet_provider_bindings.g_01_nmr_forward import processor
from magnet_provider import native_runner_boot_owner as native_owner
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor, UnixRunnerBackend, InterpretationCapability
from magnet_runner_contracts.runner_g_01_nmr_forward import session


_PRIVATE = "private-input-or-diagnostic"
_G01_TOOLS = SimpleNamespace(
    SUBMIT_INTERPRETATION_DESCRIPTION=processor.SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA=processor.submit_interpretation_value_schema(),
    SUBMIT_INTERPRETATION_STRICT=processor.SUBMIT_INTERPRETATION_STRICT,
    REPORT_INTERPRETATION_PROBLEM_DESCRIPTION=processor.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
)
_INPUT = {"smiles": "  CCO  ", "solvent": "CDCl3"}
_MODEL_INPUT = {"smiles": "  CCO  ", "h_solvent": "CDCl3", "c_solvent": "CDCl3"}


class _Lifecycle:
    """Script native confirmation; real supervision is qualified separately."""

    control_connected = True
    role = "g_01_nmr_forward"
    operation = "a" * 32
    retirement = None
    original_exit = None
    retirement_seconds = 20

    def __init__(self, connection):
        self.connection = self.science = connection
        self.control_connected = False
        self.retire_calls = self.close_calls = 0
        self._stop_requested = threading.Event()

    def connect(self, *, deadline):
        self.control_connected = True

    def request_stop(self):
        self._stop_requested.set()

    def mark_interruption(self):
        pass

    def observe_retirement(self, *, deadline=None):
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        if not self._stop_requested.wait(remaining):
            raise TimeoutError("Fixture did not observe stop before its native deadline.")
        if self.retirement is None:
            self.retire()

    def retire(self):
        if self.connection.fileno() != -1:
            raise AssertionError("Native retirement preceded scientific stream closure")
        self.retire_calls += 1
        self.retirement = Retirement(returncode=0, scratch_released=True)

    def close(self):
        if self.retire_calls != 1:
            raise AssertionError("Native ownership was released without one confirmation")
        self.close_calls += 1


class G01ProviderProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client, self.peer = socket.socketpair()
        self.peer.settimeout(3)
        self.requests = []
        self.peer_failures = []
        self.received = threading.Event()
        self.reply = _response
        self.lifecycle = _Lifecycle(self.client)
        self.directory = tempfile.TemporaryDirectory(prefix="g01-script-")
        self.addCleanup(self.directory.cleanup)
        (Path(self.directory.name) / LOCK_NAME).touch(mode=0o600)
        self.opened = patch.object(native_owner, "LifecycleSession", return_value=self.lifecycle)
        self.opened.start()
        self.backend = UnixRunnerBackend(
            socket_path=str(Path(self.directory.name) / "runner.sock"),
            startup_timeout=1, request_timeout=0.5,
        )
        self.interpreter_sources = []
        self.verbosity = "max"
        self.interpretation_value = None
        self.input_problem = None
        self.analysis = AnalysisProcessor(
            analysis_kind_ref="g01_local_fixture",
            interpreter_endpoints=authored_endpoints("g01-test", "scripted", self._interpret, tool_owner=_G01_TOOLS),
            interpretation_timeout_seconds=1, runner_backend=self.backend,
        )
        self.thread = threading.Thread(target=self._peer, daemon=True)
        self.thread.start()
        self.assertTrue(await self.analysis.ensure_ready())

    async def asyncTearDown(self):
        await self.backend.aclose()
        self.assertEqual(self.lifecycle.retire_calls, 1)
        self.assertEqual(self.lifecycle.close_calls, 1)
        self.opened.stop()
        abandon_runner_socket(self.client)
        self.thread.join(4)
        abandon_runner_socket(self.peer)
        self.assertFalse(self.thread.is_alive(), "scripted peer did not finish")
        if self.peer_failures:
            raise BaseExceptionGroup("scripted G01 peer failed", self.peer_failures)

    def _peer(self):
        """Receive exact frames until processor-owned retirement closes the stream."""

        try:
            with self.peer:
                session.send_document(self.peer, {"schema_id": session.READY_SCHEMA_ID})
                while True:
                    try:
                        request = session.receive_document(self.peer)
                    except RunnerSessionClosed:
                        return
                    session.validate_predict_request(request)
                    self.requests.append(request)
                    self.received.set()
                    response = self.reply(request)
                    if response is None:
                        continue
                    if response == "close":
                        return
                    session.send_document(self.peer, response)
        except BaseException as error:
            self.peer_failures.append(error)

    async def _process(self, text=None):
        acknowledged, instructions = _admission(self.analysis.analysis_kind_ref, json.dumps(_INPUT) if text is None else text)
        acknowledged = replace(acknowledged, start=replace(
            acknowledged.start, body=start_body(instructions.job_ref, "g01-test-attempt"),
        ))
        authority = replace(
            _authority(self.analysis.analysis_kind_ref, processor.RESULT_SCHEMA_ID, "provider_input_rejected"),
            failure_policy=parse_analysis_failure_policy(POLICY_PATH.read_bytes()),
        )
        self.availability = AsyncMock(return_value=True)
        self.retry = AsyncMock(return_value=False)
        self.conditions = AsyncMock()
        owned = self.analysis.create_session(
            authority=authority, report_availability=self.availability, wait_before_retry=self.retry,
        )
        try:
            prepared = await owned.prepare(acknowledged, instructions, report_condition=self.conditions)
            if type(prepared) is AnalysisFailure:
                return prepared
            return await owned.execute(prepared, report_condition=self.conditions)
        finally:
            await owned.retire()

    async def _interpret(self, prompt, _tools):
        """Return authored tool output; this fake does not establish extraction accuracy."""

        self.interpreter_sources.append(prompt[2]["content"])
        if self.input_problem is not None:
            name, arguments = "report_interpretation_problem", {"message": self.input_problem}
        else:
            value = self.interpretation_value
            if value is None:
                value = json.loads(prompt[2]["content"])
            name, arguments = "submit_interpretation", {"value": value, "verbosity": self.verbosity}
        return {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"g01-test-call-{len(self.interpreter_sources)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]}

    async def test_shared_solvent_requests_both_heads_and_preserves_exact_strings(self):
        solvents = processor.submit_interpretation_value_schema()["properties"]["solvent"]["enum"]
        for solvent in solvents:
            value = {**_INPUT, "solvent": solvent}
            # Ordinary JSON whitespace and member ordering are not a new input restriction.
            result = await self._process(json.dumps(value, indent=2))
            self.assertIsInstance(result, AnalysisSuccess)
            document = parse_canonical_json_bytes(result.content)
            expected = {"smiles": value["smiles"], "h_solvent": solvent, "c_solvent": solvent}
            self.assertEqual(document["model_input"], expected)
            self.assertEqual(self.requests[-1]["model_input"], expected)
            self.assertTrue(document["prediction"]["h_atom_indices"])
            self.assertTrue(document["prediction"]["c_atom_indices"])
            self.assertEqual(document["prediction"], _response(self.requests[-1])["result"])
            self.assertEqual(document["schema_id"], processor.RESULT_SCHEMA_ID)
            self.assertEqual(document["provider_attempt_key"], "g01-test-attempt")
        self.assertEqual([request["request_id"] for request in self.requests], list(range(1, len(solvents) + 1)))
        self.assertEqual(set(self.requests[0]), {"schema_id", "request_id", "model_input"})

    async def test_verbosity_filters_prediction_fields_without_changing_worker_input(self):
        documents = {}
        for level in ("low", "medium", "max"):
            self.verbosity = level
            result = await self._process()
            self.assertIsInstance(result, AnalysisSuccess)
            documents[level] = parse_canonical_json_bytes(result.content)
        low_keys = {"projected_atom_mapped_cxsmiles", "h_atom_indices", "h_shifts_ppm",
                    "h_multiplicity", "c_atom_indices", "c_shifts_ppm"}
        for level, document in documents.items():
            self.assertEqual(document["verbosity"], level)
            self.assertEqual(set(document), {"schema_id", "provider_attempt_key", "model_input", "prediction", "interpretation", "verbosity", "limitations"})
            self.assertEqual(document["limitations"], documents["max"]["limitations"])
            limitation = " ".join(document["limitations"]).casefold()
            self.assertIn("molecular graph", limitation)
            self.assertIn("conformer counts are not applied", limitation)
            self.assertEqual(document["model_input"], documents["max"]["model_input"])
            expected = low_keys if level == "low" else low_keys | {"h_reported_j_candidates_hz", "h_reported_j_count_probabilities"}
            self.assertEqual(set(document["prediction"]), expected)
            self.assertEqual(document["prediction"], {k: documents["max"]["prediction"][k] for k in expected})
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(all(request["model_input"] == self.requests[0]["model_input"] for request in self.requests))
        self.assertTrue(all(set(request) == {"schema_id", "request_id", "model_input"} for request in self.requests))

    async def test_invalid_tool_values_are_not_prediction_inputs(self):
        inputs = (
            "null", "[]", "{}",
            json.dumps({**_INPUT, "extra": _PRIVATE}),
            json.dumps({"smiles": "CCO"}),
            json.dumps({"solvent": "CDCl3"}),
            json.dumps({**_INPUT, "smiles": ""}),
            json.dumps({**_INPUT, "solvent": ""}),
            json.dumps({**_INPUT, "solvent": None}),
            json.dumps({**_INPUT, "solvent": 1}),
            json.dumps({**_INPUT, "smiles": None}),
            json.dumps({**_INPUT, "nuclei": ["1H"]}),
            json.dumps({"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "CDCl3"}),
            json.dumps({"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": None}),
            json.dumps({"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "DMSO-d6"}),
            json.dumps({**_INPUT, "smiles": "\ud800"}),
            json.dumps({**_INPUT, "solvent": float("nan")}),
            json.dumps({**_INPUT, "solvent": "\ud800"}),
            *(json.dumps({**_INPUT, "solvent": solvent}) for solvent in
              ("mixed", "not_known", " CDCl3 ", "DMSO", "chloroform", _PRIVATE)),
        )
        for text in inputs:
            with self.subTest(text_shape=len(text)):
                with self.assertRaises(InterpreterProtocolError):
                    InterpretationCapability().construct_interpretation(json.loads(text))
        self.assertEqual(self.requests, [])
        self.assertTrue(await self.analysis.ensure_ready())
        self.assertIsInstance((await self._process()), AnalysisSuccess)
        self.assertEqual(self.requests[0]["request_id"], 1)

    async def test_unsupported_solvent_is_repaired_to_an_input_problem_without_prediction(self):
        """Return unsupported source evidence to interpretation, without substituting a solvent."""

        self.interpretation_value = {**_INPUT, "solvent": _PRIVATE}
        prompts = []

        async def reply(prompt, tools):
            prompts.append(json.loads(json.dumps(prompt)))
            if self.interpreter_sources:
                self.input_problem = "Cannot predict NMR properties: provide a supported solvent label."
            return await self._interpret(prompt, tools)

        self.analysis = AnalysisProcessor(
            analysis_kind_ref="g01_local_fixture",
            interpreter_endpoints=authored_endpoints("g01-test", "scripted", reply, tool_owner=_G01_TOOLS),
            interpretation_timeout_seconds=1, runner_backend=self.backend,
        )
        with self.assertRaises(InterpreterUnavailable):
            await self._process(json.dumps(self.interpretation_value))
        self.assertEqual(self.requests, [])
        self.assertEqual(len(prompts), 2)
        feedback = " ".join(message.get("content") or "" for message in prompts[1][3:])
        self.assertIn("supported single-solvent label", feedback)
        self.assertNotIn(_PRIVATE, feedback)

    async def test_source_admission_rejects_before_interpretation_or_prediction(self):
        # Empty Job input is already rejected by VerifiedJobInput. Exercise
        # capability admission only with sources that cross that prior boundary.
        for text in ("\x00", "\x01", "\u200b", "x" * 16385):
            result = await self._process(text)
            self.assertEqual(result.code, "input_rejected")
            self.assertTrue(result.message.startswith("Cannot prepare the prediction request:"))
            self.assertIn("16385" if len(text) > 16384 else f"U+{ord(text):04X}", result.message)
        self.assertEqual(self.interpreter_sources, [])
        self.assertEqual(self.requests, [])

    async def test_freeform_and_json_sources_both_use_the_interpreter(self):
        self.interpretation_value = _INPUT
        for text in ("SMILES: CCO\nSolvent: CDCl3", json.dumps(_INPUT)):
            self.assertIsInstance((await self._process(text)), AnalysisSuccess)
        self.assertEqual(self.interpreter_sources, ["SMILES: CCO\nSolvent: CDCl3", json.dumps(_INPUT)])
        self.assertEqual(len(self.requests), 2)

    async def test_unverified_report_does_not_invoke_prediction_or_publish_report(self):
        self.input_problem = "Cannot predict NMR properties: provide explicit SMILES and one shared solvent."
        sources = ("ethanol in CDCl3", "SMILES: CCO", "SMILES: CCO; 1H solvent: CDCl3; 13C solvent: DMSO-d6")
        for text in sources:
            with self.assertRaises(InterpreterUnavailable) as caught:
                await self._process(text)
            self.assertIs(InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED, caught.exception.reason)
        self.assertEqual(list(sources), self.interpreter_sources)
        self.assertEqual(self.requests, [])

    async def test_interpreter_failures_propagate_without_retry_or_prediction(self):
        for reason in InterpreterUnavailableReason:
            with self.subTest(reason=reason):
                failure = InterpreterUnavailable(reason, ("g01-test",))
                cause = RuntimeError("original interpreter failure")
                failure.__cause__ = cause
                with patch.object(processor, "interpret", autospec=True, side_effect=failure) as interpret:
                    with self.assertLogs("magnet_provider", level="DEBUG") as logs:
                        with self.assertRaises(InterpreterUnavailable) as caught:
                            await self._process()
                self.assertIs(caught.exception, failure)
                self.assertIs(caught.exception.__cause__, cause)
                self.assertIn("unavailable", "\n".join(logs.output))
                self.assertIn("g01-test", "\n".join(logs.output))
                interpret.assert_awaited_once()
                self.retry.assert_not_awaited()
                self.availability.assert_not_awaited()
                self.conditions.assert_not_awaited()
        self.assertEqual(self.requests, [])

    async def test_interpreter_route_events_do_not_publish_source_text(self):
        self.interpretation_value = _INPUT
        with self.assertLogs("magnet_provider", level="DEBUG") as logs:
            await self._process(_PRIVATE)
        rendered = "\n".join(logs.output)
        self.assertIn("submitted_interpretation", rendered)
        self.assertIn("g01-test", rendered)
        self.assertNotIn(_PRIVATE, rendered)

    async def test_loaded_rejection_preserves_diagnostic_and_keeps_boot(self):
        diagnostic = "Cannot predict hydrogen: no eligible 1H atoms."
        self.reply = lambda request: {
            **_failure(request, session.PREDICT_REJECTED_SCHEMA_ID), "diagnostic": diagnostic,
        }
        result = await self._process()
        self.assertIs(type(result), AnalysisFailure)
        self.assertEqual((result.code, result.message), ("input_rejected", diagnostic))
        self.assertEqual(self.client.fileno() >= 0, True)
        self.reply = _response
        self.assertTrue(await self.analysis.ensure_ready())
        self.assertIsInstance((await self._process()), AnalysisSuccess)
        self.assertEqual([request["request_id"] for request in self.requests], [1, 2])

    async def test_execution_failure_preserves_worker_diagnostic_and_retires_boot(self):
        diagnostic = "Cannot return NMR predictions: a predicted value is not a number (NaN) or is infinite."
        self.reply = lambda request: {
            **_failure(request, session.PREDICT_FAILED_SCHEMA_ID), "diagnostic": diagnostic,
        }
        from magnet_provider.runner_session import RunnerExecutionFailed

        with self.assertRaises(RunnerExecutionFailed) as caught:
            await self._process()
        self.assertEqual(diagnostic, caught.exception.diagnostic)
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(-1, self.client.fileno())
        self.assertEqual(1, len(self.requests))

    async def test_lost_reply_is_indeterminate_and_never_replayed(self):
        self.reply = lambda request: "close"
        with self.assertRaises(AnalysisOutcomeUnresolved):
            await self._process()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.lifecycle.original_exit)

    async def test_invalid_reply_is_a_protocol_fault_without_retry(self):
        self.reply = lambda request: {**_response(request), "request_id": 91}
        with self.assertRaises(RunnerSessionError):
            await self._process()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_wrong_reply_propagates_without_retry_or_private_response_fields(self):
        def wrong_reply(request):
            response = _response(request)
            response["request_id"] = 91
            response["result"]["projected_atom_mapped_cxsmiles"] = _PRIVATE
            return response

        self.reply = wrong_reply
        with self.assertLogs("magnet_provider", level="DEBUG") as logs:
            with self.assertRaises(RunnerSessionError) as caught:
                await self._process(json.dumps({**_INPUT, "smiles": _PRIVATE}))
        self.assertNotIn(_PRIVATE, str(caught.exception) + "\n".join(logs.output))
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)
        self.availability.assert_not_awaited()
        self.retry.assert_not_awaited()

    async def test_timeout_is_indeterminate_and_joins_io_without_replay(self):
        self.reply = lambda request: None
        with self.assertRaises(AnalysisOutcomeUnresolved):
            await self._process()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_cancellation_interrupts_and_joins_the_prediction(self):
        self.reply = lambda request: None
        task = asyncio.create_task(self._process())
        self.assertTrue(await asyncio.to_thread(self.received.wait, 1))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.backend.aclose()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_filtered_result_fits_cap_without_recomputing_prediction(self):
        self.verbosity = "low"
        baseline = await self._process()
        cap = len(baseline.content)
        for level, maximum, succeeds in (("max", cap, False), ("low", cap, True), ("low", cap - 1, False)):
            self.verbosity = level
            before = len(self.requests)
            with patch.object(processor, "MAX_RESULT_BYTES", maximum):
                result = await self._process()
            self.assertEqual(len(self.requests), before + 1)
            if succeeds:
                self.assertIsInstance(result, AnalysisSuccess)
                self.assertEqual(result.content, baseline.content)
            else:
                self.assertIs(type(result), AnalysisFailure)
                self.assertEqual(result.code, "result_too_large")

    async def test_exact_provider_cap_and_one_byte_over_have_different_outcomes(self):
        baseline = await self._process()
        full = parse_canonical_json_bytes(baseline.content)
        structure = full["prediction"]["projected_atom_mapped_cxsmiles"]
        empty_size = len(baseline.content) - len(structure.encode("utf-8"))
        for extra in (0, 1):
            padding = "x" * (processor.MAX_RESULT_BYTES - empty_size + extra)
            self.reply = lambda request: {
                **_response(request), "result": {
                    **_response(request)["result"], "projected_atom_mapped_cxsmiles": padding,
                },
            }
            result = await self._process()
            if extra == 0:
                self.assertIsInstance(result, AnalysisSuccess)
                self.assertEqual(len(result.content), processor.MAX_RESULT_BYTES)
            else:
                self.assertIs(type(result), AnalysisFailure)
                self.assertEqual(result.code, "result_too_large")
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(await self.analysis.ensure_ready())


class G01ProviderInstallationTests(unittest.TestCase):
    def test_installed_solvent_schema_uses_the_release_config_selected_original_resource(self):
        """Bind the lightweight package to the fixed reviewed release, without a second vocabulary."""

        root = Path("/reviewed-root/models/g_01_nmr_forward")
        project = tomllib.loads((root / "pyproject.toml").read_text())
        package = "magnet_provider_bindings.g_01_nmr_forward.solvent_vocabulary"
        resource_path = project["tool"]["setuptools"]["package-dir"][package] + "/solvent_vocab.json"
        # The reviewed config has one plain data.solvent_vocab scalar. This
        # checks its packaging seam, not arbitrary operator YAML syntax.
        selected = [line.removeprefix("  solvent_vocab: ") for line in
                    (root / "runner/release/config.yaml").read_text().splitlines()
                    if line.startswith("  solvent_vocab: ")]
        self.assertEqual(["magnet/datasets/" + value for value in selected], [resource_path])
        original = (root / resource_path).read_bytes()
        self.assertEqual(files(package).joinpath("solvent_vocab.json").read_bytes(), original)
        manifest = dict(line.split("  ", 1)[::-1] for line in
                        (root / "runner/release/artifacts.sha256").read_text().splitlines())
        self.assertEqual(sha256(original).hexdigest(), manifest[resource_path])
        labels = processor.submit_interpretation_value_schema()["properties"]["solvent"]["enum"]
        self.assertEqual(labels, sorted(json.loads(original)["label_to_id"].keys() - {"mixed", "not_known"}))

    def test_provider_is_installed_without_scientific_or_model_sdk_imports(self):
        files = metadata.distribution("magnet-runner-contract-g01").files
        self.assertIn("magnet_provider_bindings/g_01_nmr_forward/processor.py", {str(path) for path in files})
        self.assertTrue(Path(processor.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()))
        result = subprocess.run([
            sys.executable, "-B", "-P", "-c",
            "import sys\n"
            "for name in ('torch','torch_geometric','rdkit','omegaconf','numpy','inclusive','openai'):\n"
            "    sys.modules[name] = None\n"
            "from magnet_provider_bindings.g_01_nmr_forward.processor import UnixRunnerBackend\n"
            "owner = UnixRunnerBackend(socket_path='/unused', startup_timeout=1, request_timeout=1)\n"
            "import asyncio\nasyncio.run(owner.aclose())\n",
        ], capture_output=True, text=True, check=False, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


def _failure(request, schema_id):
    return {"schema_id": schema_id, "request_id": request["request_id"], "diagnostic": _PRIVATE}


def _response(request):
    """Produce synthetic valid rows, without chemistry or numeric inference claims."""

    h = request["model_input"]["h_solvent"] is not None
    c = request["model_input"]["c_solvent"] is not None
    decimal = "0.1234567890123456789012345"
    return {
        "schema_id": session.PREDICT_RESPONSE_SCHEMA_ID, "request_id": request["request_id"],
        "result": {
            "projected_atom_mapped_cxsmiles": "synthetic-projected-structure",
            "h_atom_indices": [1] if h else [], "h_shifts_ppm": [decimal] if h else [],
            "h_reported_j_candidates_hz": [[decimal] * 8] if h else [],
            "h_reported_j_count_probabilities": [[decimal] * 9] if h else [],
            "h_multiplicity": ["s"] if h else [],
            "c_atom_indices": [0] if c else [], "c_shifts_ppm": [decimal] if c else [],
        },
    }


class G01RetirementEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_retirement_reaches_info_sink_after_owner_close(self):
        from magnet_provider import native_runner_boot_owner as binding

        order = []
        owner = self.lifecycle()

        def retire(*, deadline=None):
            order.append("retire")
            owner.retirement = Retirement(returncode=-15, scratch_released=True)

        owner.observe_retirement = Mock(side_effect=retire)
        owner.close = lambda: order.append(("close", len(captured.records)))
        control = await self.control(owner)
        with self.assertLogs("magnet_provider.provider_event_logging", level="INFO") as captured:
            await binding._retire_lifecycle(control)
        self.assertEqual(order, ["retire", ("close", 0)])
        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        self.assertEqual(record.levelname, "INFO")
        self.assertEqual(record.getMessage(), (
            "provider_event='runner_child_retirement_confirmed'; runner_role='g_01_nmr_forward'; "
            "operation='" + "c" * 32 + "'; returncode=-15; scratch_released=True"
        ))

        failure = OSError(5, "private-retirement-cause")
        owner = self.lifecycle()
        owner.observe_retirement = Mock(side_effect=failure)
        control = await self.control(owner)
        with patch.object(binding.ProviderEventLogging, "load") as logging_loader:
            with self.assertRaises(OSError) as caught:
                await binding._retire_lifecycle(control)
        self.assertIs(caught.exception, failure)
        owner.close.assert_not_called()
        logging_loader.assert_not_called()

    async def test_event_sink_failure_still_releases_confirmed_native_owner(self):
        from magnet_provider import native_runner_boot_owner as binding

        failure = OSError(5, "private-log-sink-cause")
        for failing_load in (False, True):
            with self.subTest(failing_load=failing_load):
                owner = self.lifecycle()
                control = await self.control(owner)
                with patch.object(binding.ProviderEventLogging, "load", side_effect=failure if failing_load else None,
                                  return_value=SimpleNamespace(emit=Mock(side_effect=failure))):
                    diagnostic = await binding._retire_lifecycle(control)
                self.assertIs(diagnostic, failure)
                owner.close.assert_called_once_with()

    async def test_native_close_failure_still_propagates_without_logging(self):
        from magnet_provider import native_runner_boot_owner as binding

        failure = OSError(5, "private-close-cause")
        owner = self.lifecycle()
        owner.close.side_effect = failure
        control = await self.control(owner)
        with patch.object(binding.ProviderEventLogging, "load") as logging_loader:
            with self.assertRaises(OSError) as caught:
                await binding._retire_lifecycle(control)
        self.assertIs(caught.exception, failure)
        logging_loader.assert_not_called()

    def lifecycle(self):
        lifecycle = SimpleNamespace(
            role="g_01_nmr_forward", operation="c" * 32, control_connected=True, science=object(),
            retirement=None, retirement_seconds=20,
            original_exit=None, close=Mock(),
            connect=Mock(), request_stop=Mock(), mark_interruption=Mock(),
        )
        def observe(*, deadline=None):
            lifecycle.retirement = Retirement(returncode=0, scratch_released=True)
        lifecycle.observe_retirement = Mock(side_effect=observe)
        return lifecycle

    async def control(self, lifecycle):
        control = native_owner.AsyncRunnerSession(lifecycle)
        await control.connect(wait_seconds=1)
        return control

    def native_owner(self):
        owner = native_owner.NativeRunnerBootOwner(
            socket_path="/unused", role="g_01_nmr_forward", resource_key="fixture",
            startup_timeout=1, maximum_frame_bytes=1024, validate_ready=Mock(), build_runner=Mock(),
        )
        self.addAsyncCleanup(owner.aclose)
        return owner

    async def test_ready_boot_keeps_logging_failure_separate_from_cleanup(self):
        owner = self.native_owner()
        failure = OSError(5, "private-ready-sink")
        runner, lifecycle = SimpleNamespace(aclose=AsyncMock()), self.lifecycle()
        control = await self.control(lifecycle)
        boot = native_owner._LifecycleBoot(runner, control, owner)
        with patch.object(native_owner.ProviderEventLogging, "load", side_effect=failure):
            self.assertIsNone(await boot.aclose())
        self.assertIs(owner.retirement_diagnostic, failure)
        runner.aclose.assert_awaited_once()
        lifecycle.observe_retirement.assert_called_once()
        lifecycle.request_stop.assert_called_once()
        lifecycle.close.assert_called_once()

    async def test_opening_cleanup_retains_first_diagnostic_across_operations(self):
        owner = self.native_owner()
        first, second = OSError(5, "private-first-sink"), OSError(6, "private-second-sink")
        for failure in (first, second):
            lifecycle = self.lifecycle()
            owner._opening_session = lifecycle
            owner._opening_control = await self.control(lifecycle)
            with patch.object(native_owner.ProviderEventLogging, "load", side_effect=failure):
                await owner._settle_opening()
            self.assertIsNone(owner._opening_session)
            self.assertIsNone(owner._opening_retirement)
            self.assertIs(owner.retirement_diagnostic, first)
            lifecycle.close.assert_called_once()

    async def test_pre_ready_retry_retains_diagnostic_after_opening_is_cleared(self):
        owner = self.native_owner()
        first, second = self.lifecycle(), self.lifecycle()
        failure = OSError(5, "private-pre-ready-sink")
        runner = SimpleNamespace(aclose=AsyncMock())
        with (
            patch.object(owner, "_read_lock_identity", return_value=(1, 2)),
            patch.object(native_owner, "_check_opening_interrupt"),
            patch.object(native_owner.select, "select", return_value=([], [], [])),
            patch.object(native_owner, "LifecycleSession", side_effect=(first, second)),
            patch.object(native_owner, "admit_ready_runner_stream", side_effect=(RunnerSessionClosed(), object())),
            patch.object(native_owner, "abandon_runner_socket"),
            patch.object(owner, "_build_runner", return_value=runner),
            patch.object(native_owner.ProviderEventLogging, "load", side_effect=failure),
        ):
            boot = await owner._open_runner_boot(startup_deadline=time.monotonic() + 5, interrupt_fd=0)
            self.assertIs(owner.retirement_diagnostic, failure)
            self.assertIsNone(owner._opening_session)
            await boot.aclose()
        self.assertIs(owner.retirement_diagnostic, failure)
        first.close.assert_called_once()
        second.close.assert_called_once()


class G01SdkLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_control_deadline_remains_readiness_unavailable(self):
        import os
        import tempfile
        from provider_core.runner import LOCK_NAME

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            descriptor = os.open(root / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            backend = UnixRunnerBackend(
                socket_path=str(root / "runner.sock"), startup_timeout=0.1, request_timeout=1,
            )
            try:
                self.assertFalse(await backend.ensure_ready())
                self.assertFalse(await backend.ensure_ready())
            finally:
                await backend.aclose()

    async def test_ready_interruption_and_retirement_allow_next_native_operation(self):
        import os
        import signal
        import tempfile
        import time
        from provider_core.runner import LOCK_NAME
        from magnet_provider import runner_lifecycle as lifecycle

        # This child supplies only the real scientific READY frame. Its exit
        # gate separates prompt stream interruption from confirmed retirement.
        child_source = """
import argparse, json, os, select, signal, socket, time
from pathlib import Path
from magnet_runner_contracts.runner_g_01_nmr_forward.session import READY_SCHEMA_ID, send_document
parser = argparse.ArgumentParser()
parser.add_argument('--fixture-root', required=True)
parser.add_argument('--device', choices=('cpu',), required=True)
parser.add_argument('--session-fd', type=int, required=True)
parser.add_argument('--lease-fd', type=int, required=True)
parser.add_argument('--operation', required=True)
args = parser.parse_args()
root = Path(args.fixture_root)
science = socket.socket(fileno=args.session_fd)
lease = os.fstat(args.lease_fd)
record = {'operation': args.operation, 'pid': os.getpid(), 'lease': [lease.st_dev, lease.st_ino]}
def finish(*_signal):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if select.select([science], [], [], 1)[0] and science.recv(1) == b'':
        (root / (args.operation + '.science-closed')).touch()
    while not (root / 'allow-exit').exists():
        time.sleep(0.01)
    os._exit(0)
signal.signal(signal.SIGTERM, finish)
pending = root / (args.operation + '.pending')
pending.write_text(json.dumps(record))
pending.replace(root / (args.operation + '.json'))
while not (root / 'allow-ready').exists():
    time.sleep(0.01)
send_document(science, {'schema_id': READY_SCHEMA_ID})
while True:
    if select.select([science], [], [], 0.02)[0]:
        finish()
"""
        with tempfile.TemporaryDirectory(prefix="g01-sdk-") as temporary:
            directory = Path(temporary)
            scratch, status = directory / "scratch", directory / "status"
            scratch.mkdir(mode=0o700)
            status.mkdir(mode=0o700)
            lock = directory / LOCK_NAME
            lock.touch(mode=0o600)
            identity = lock.stat().st_dev, lock.stat().st_ino
            worker = directory / "ready_only.py"
            worker.write_text(child_source)
            log_path = directory / "supervisor.log"
            backends, pidfds = [], []
            opening = None

            async def wait_for(predicate, *, seconds=5):
                deadline = time.monotonic() + seconds
                while not predicate():
                    if time.monotonic() >= deadline:
                        self.fail("G01 SDK fixture did not reach its bounded lifecycle fact")
                    await asyncio.sleep(0.01)

            def records():
                return [json.loads(item.read_text()) for item in directory.glob("*.json")]

            def retired(operation):
                return f"event=child_retired operation={operation} " in log_path.read_text()

            def backend():
                instance = UnixRunnerBackend(
                    socket_path=str(directory / "runner.sock"),
                    startup_timeout=lifecycle.STARTUP_SECONDS, request_timeout=1,
                )
                backends.append(instance)
                return instance

            with log_path.open("wb") as output:
                supervisor = subprocess.Popen([
                    sys.executable, "-I", "-B", "-m", "provider_core.runner",
                    "--role", "g_01_nmr_forward",
                    "--socket", str(directory / "runner.sock"),
                    "--scratch", str(scratch), "--status-directory", str(status),
                    "--owner-session-lifetime",
                    "--startup-seconds", str(lifecycle.STARTUP_SECONDS),
                    "--terminate-seconds", str(lifecycle.TERMINATE_SECONDS),
                    "--kill-seconds", str(lifecycle.KILL_SECONDS),
                    "--cleanup-seconds", str(lifecycle.CLEANUP_SECONDS),
                    "--", sys.executable, "-I", "-B", str(worker),
                    "--fixture-root", str(directory), "--device", "cpu",
                ], stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
                try:
                    first = backend()
                    opening = asyncio.create_task(first.ensure_ready())
                    await wait_for(lambda: len(records()) == 1)
                    first_record = records()[0]
                    pidfds.append(os.pidfd_open(first_record["pid"]))
                    self.assertEqual(tuple(first_record["lease"]), identity)
                    interrupted_at = time.monotonic()
                    opening.cancel()
                    await wait_for(lambda: (directory / (first_record["operation"] + ".science-closed")).exists(), seconds=1)
                    self.assertLess(time.monotonic() - interrupted_at, 1)
                    self.assertFalse(opening.done(), "Native retirement was claimed before the child exit gate")
                    self.assertFalse(retired(first_record["operation"]))
                    (directory / "allow-exit").touch()
                    with self.assertRaises(asyncio.CancelledError):
                        await opening
                    await first.aclose()
                    await wait_for(lambda: retired(first_record["operation"]))
                    self.assertEqual(list(scratch.iterdir()), [])
                    self.assertIsNone(supervisor.poll())

                    (directory / "allow-ready").touch()
                    second = backend()
                    self.assertTrue(await second.ensure_ready())
                    await wait_for(lambda: len(records()) == 2)
                    second_record = next(item for item in records() if item["operation"] != first_record["operation"])
                    pidfds.append(os.pidfd_open(second_record["pid"]))
                    self.assertEqual(tuple(second_record["lease"]), identity)
                    self.assertEqual((lock.stat().st_dev, lock.stat().st_ino), identity)
                    self.assertIsNone(supervisor.poll())
                    await second.aclose()
                    await wait_for(lambda: retired(second_record["operation"]))
                    self.assertEqual(list(scratch.iterdir()), [])
                    self.assertIsNone(supervisor.poll())
                finally:
                    (directory / "allow-exit").touch()
                    if opening is not None and not opening.done():
                        opening.cancel()
                        await asyncio.gather(opening, return_exceptions=True)
                    cleanup = await asyncio.gather(*(item.aclose() for item in backends), return_exceptions=True)
                    # pidfds target only these actual children if teardown fails;
                    # a recycled numeric PID can never become a signal target.
                    for descriptor in pidfds:
                        try:
                            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if supervisor.poll() is None:
                        supervisor.terminate()
                    try:
                        await asyncio.to_thread(supervisor.wait, lifecycle.RETIREMENT_SECONDS + 5)
                    except subprocess.TimeoutExpired:
                        supervisor.kill()
                        await asyncio.to_thread(supervisor.wait, 5)
                    for descriptor in pidfds:
                        os.close(descriptor)
                    failures = [error for error in cleanup if isinstance(error, BaseException)]
                    if failures:
                        raise BaseExceptionGroup("G01 SDK fixture owners did not all retire.", failures)
