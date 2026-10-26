"""Exercise installed G01 Job adaptation over real scripted socket frames.

These peers supply synthetic results, not chemistry or checkpoint inference.
The maintained runtime checker uses the same processor with the real worker.
"""

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

import asyncio
from hashlib import sha256
from importlib import metadata
from importlib.resources import files
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.analysis_contract import (
    AnalysisIndeterminate, AnalysisRequest, AnalysisSucceeded, AnalysisUnavailable, ClassifiedAnalysisFailure,
)
from magnet_provider.analysis_execution import (
    AnalysisExecutionError, AnalysisExecutionFailureReason,
    execute_analysis_until_available,
)
from magnet_provider.attempt_progress import ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID, AttemptProgressPhase
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from provider_core.job_input import VerifiedJobInput
from magnet_provider.interpreter import InterpreterEndpoint, InterpreterToolInvocation, InterpreterTurn, InterpreterProtocolError, InterpreterUnavailable, InterpreterUnavailableReason
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.runner_session import (
    RunnerSessionClosed, RunnerSessionError, abandon_runner_socket,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.g_01_nmr_forward import processor
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor, UnixRunnerBackend, InterpretationCapability
from magnet_runner_contracts.runner_g_01_nmr_forward import session


_PRIVATE = "private-input-or-diagnostic"
_INPUT = {"smiles": "  CCO  ", "solvent": "CDCl3"}
_MODEL_INPUT = {"smiles": "  CCO  ", "h_solvent": "CDCl3", "c_solvent": "CDCl3"}


class _Progress:
    """Retain local phases without pretending to publish API progress."""

    def __init__(self):
        self.phases = []

    async def report(self, phase):
        self.phases.append(phase)


class G01ProviderProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client, self.peer = socket.socketpair()
        self.peer.settimeout(3)
        self.requests = []
        self.peer_failures = []
        self.received = threading.Event()
        self.reply = _response
        self.opened = patch.object(processor, "open_ready_runner_session", return_value=self.client)
        self.opened.start()
        self.backend = UnixRunnerBackend(
            socket_path="/unused-fixture-socket",
            startup_timeout=1, request_timeout=0.5,
        )
        self.interpreter_sources = []
        self.verbosity = "max"
        self.interpretation_value = None
        self.input_problem = None
        self.analysis = AnalysisProcessor(
            analysis_kind_ref="g01_local_fixture",
            interpreter_endpoints=(InterpreterEndpoint("g01-test", "scripted", self._interpret),),
            interpretation_timeout_seconds=1, runner_backend=self.backend,
        )
        self.thread = threading.Thread(target=self._peer, daemon=True)
        self.thread.start()
        self.assertTrue(await self.analysis.ensure_ready())

    async def asyncTearDown(self):
        await self.backend.aclose()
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
        progress = _Progress()
        result = await self.analysis.process(
            _request(json.dumps(_INPUT) if text is None else text), progress=progress,
        )
        return result, progress.phases

    async def _interpret(self, prompt):
        """Return authored tool output; this fake does not establish extraction accuracy."""

        self.interpreter_sources.append(prompt[2]["content"])
        if self.input_problem is not None:
            name, arguments = "report_input_problem", {"message": self.input_problem}
        else:
            value = self.interpretation_value
            if value is None:
                value = json.loads(prompt[2]["content"])
            name, arguments = "submit_interpretation", {"value": value, "verbosity": self.verbosity}
        return InterpreterTurn(
            assistant_message={"role": "assistant", "content": None, "tool_calls": [{
                "id": "g01-test-call", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]},
            invocation=InterpreterToolInvocation(name, arguments),
            tool_call_ids=("g01-test-call",),
        )

    async def test_shared_solvent_requests_both_heads_and_preserves_exact_strings(self):
        solvents = processor.submit_interpretation_value_schema()["properties"]["solvent"]["enum"]
        for solvent in solvents:
            value = {**_INPUT, "solvent": solvent}
            # Ordinary JSON whitespace and member ordering are not a new input restriction.
            result, phases = await self._process(json.dumps(value, indent=2))
            self.assertIsInstance(result, AnalysisSucceeded)
            document = parse_canonical_json_bytes(result.canonical_result)
            expected = {"smiles": value["smiles"], "h_solvent": solvent, "c_solvent": solvent}
            self.assertEqual(document["model_input"], expected)
            self.assertEqual(self.requests[-1]["model_input"], expected)
            self.assertTrue(document["prediction"]["h_atom_indices"])
            self.assertTrue(document["prediction"]["c_atom_indices"])
            self.assertEqual(document["prediction"], _response(self.requests[-1])["result"])
            self.assertEqual(document["schema_id"], processor.RESULT_SCHEMA_ID)
            self.assertEqual(document["provider_attempt_key"], "g01-test-attempt")
            self.assertEqual(phases, [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING])
        self.assertEqual([request["request_id"] for request in self.requests], list(range(1, len(solvents) + 1)))
        self.assertEqual(set(self.requests[0]), {"schema_id", "request_id", "model_input"})

    async def test_verbosity_filters_prediction_fields_without_changing_worker_input(self):
        documents = {}
        for level in ("low", "medium", "max"):
            self.verbosity = level
            result, _ = await self._process()
            self.assertIsInstance(result, AnalysisSucceeded)
            documents[level] = parse_canonical_json_bytes(result.canonical_result)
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
        self.assertIsInstance((await self._process())[0], AnalysisSucceeded)
        self.assertEqual(self.requests[0]["request_id"], 1)

    async def test_unsupported_solvent_is_repaired_to_an_input_problem_without_prediction(self):
        """Return unsupported source evidence to interpretation, without substituting a solvent."""

        self.interpretation_value = {**_INPUT, "solvent": _PRIVATE}
        prompts = []

        async def reply(prompt):
            prompts.append(prompt.copy())
            if self.interpreter_sources:
                self.input_problem = "Cannot predict NMR properties: provide a supported solvent label."
            return await self._interpret(prompt)

        self.analysis = AnalysisProcessor(
            analysis_kind_ref="g01_local_fixture",
            interpreter_endpoints=(InterpreterEndpoint("g01-test", "scripted", reply),),
            interpretation_timeout_seconds=1, runner_backend=self.backend,
        )
        result, phases = await self._process(json.dumps(self.interpretation_value))
        self.assertEqual(result.kind, "reported_input_problem")
        self.assertEqual(phases, [AttemptProgressPhase.PREPARING])
        self.assertEqual(self.requests, [])
        self.assertEqual(len(prompts), 2)
        feedback = " ".join(message.get("content") or "" for message in prompts[1][3:])
        self.assertIn("supported single-solvent label", feedback)
        self.assertNotIn(_PRIVATE, feedback)

    async def test_source_admission_rejects_before_interpretation_or_prediction(self):
        # Empty Job input is already rejected by VerifiedJobInput. Exercise
        # capability admission only with sources that cross that prior boundary.
        for text in ("\x00", "\x01", "\u200b", "x" * 16385):
            result, phases = await self._process(text)
            self.assertEqual(result.kind, "provider_input_rejected")
            self.assertTrue(result.reported_message.startswith("Cannot prepare the prediction request:"))
            self.assertIn("16385" if len(text) > 16384 else f"U+{ord(text):04X}", result.reported_message)
            self.assertEqual(phases, [AttemptProgressPhase.PREPARING])
        self.assertEqual(self.interpreter_sources, [])
        self.assertEqual(self.requests, [])

    async def test_freeform_and_json_sources_both_use_the_interpreter(self):
        self.interpretation_value = _INPUT
        for text in ("SMILES: CCO\nSolvent: CDCl3", json.dumps(_INPUT)):
            self.assertIsInstance((await self._process(text))[0], AnalysisSucceeded)
        self.assertEqual(self.interpreter_sources, ["SMILES: CCO\nSolvent: CDCl3", json.dumps(_INPUT)])
        self.assertEqual(len(self.requests), 2)

    async def test_reported_input_problem_does_not_invoke_prediction(self):
        self.input_problem = "Cannot predict NMR properties: provide explicit SMILES and one shared solvent."
        for text in ("ethanol in CDCl3", "SMILES: CCO", "SMILES: CCO; 1H solvent: CDCl3; 13C solvent: DMSO-d6"):
            result, phases = await self._process(text)
            self.assertEqual(result.kind, "reported_input_problem")
            self.assertEqual(result.reported_message, self.input_problem)
            self.assertEqual(phases, [AttemptProgressPhase.PREPARING])
        self.assertEqual(self.requests, [])

    async def test_interpreter_unavailability_is_retryable_before_prediction(self):
        """Prove G01 outcome mapping; shared interpreter tests own deadline/fallback mechanics."""

        for reason, kind in (
            (InterpreterUnavailableReason.PROMPT_UNAVAILABLE, "interpreter_prompt_unavailable"),
            (InterpreterUnavailableReason.DEADLINE_EXCEEDED, "interpreter_deadline_exceeded"),
            (InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED, "interpreter_endpoints_exhausted"),
        ):
            with patch.object(processor, "interpret", side_effect=InterpreterUnavailable(
                reason, attempted_configuration_ids=("g01-test",),
            )):
                result, phases = await self._process()
            self.assertEqual(result, AnalysisUnavailable(kind))
            self.assertEqual(phases, [AttemptProgressPhase.PREPARING])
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
        result, _ = await self._process()
        self.assertEqual(result, ClassifiedAnalysisFailure(
            "model_input_rejected", ProviderDiagnosticText(diagnostic),
        ))
        self.assertEqual(self.client.fileno() >= 0, True)
        self.reply = _response
        self.assertTrue(await self.analysis.ensure_ready())
        self.assertIsInstance((await self._process())[0], AnalysisSucceeded)
        self.assertEqual([request["request_id"] for request in self.requests], [1, 2])

    async def test_execution_failure_preserves_worker_diagnostic_and_retires_boot(self):
        diagnostic = "Cannot return NMR predictions: a predicted value is not a number (NaN) or is infinite."
        self.reply = lambda request: {
            **_failure(request, session.PREDICT_FAILED_SCHEMA_ID), "diagnostic": diagnostic,
        }
        result, _ = await self._process()
        self.assertEqual(result, ClassifiedAnalysisFailure(
            "runner_execution_failed", ProviderDiagnosticText(diagnostic),
        ))
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_lost_reply_is_indeterminate_and_never_replayed(self):
        self.reply = lambda request: "close"
        result, _ = await self._process()
        self.assertIsInstance(result, AnalysisIndeterminate)
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_invalid_reply_is_a_protocol_fault_without_retry(self):
        self.reply = lambda request: {**_response(request), "request_id": 91}
        with self.assertRaises(RunnerSessionError):
            await self._process()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_wrong_reply_reaches_processor_fault_owner_without_retry(self):
        """Exercise the framed G01-to-owner join, not native inference or API delivery."""

        def wrong_reply(request):
            response = _response(request)
            response["request_id"] = 91
            response["result"]["projected_atom_mapped_cxsmiles"] = _PRIVATE
            return response

        def progress_receipt(command):
            return canonical_json_bytes({
                "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
                "execution_attempt_ref": command.execution_attempt_ref,
                "phase": command.phase.value, "condition_code": command.condition_code,
                "updated_at": "2026-08-01T00:00:00Z",
            })

        self.reply = wrong_reply
        availability, retry = AsyncMock(), AsyncMock()
        with self.assertLogs("magnet_provider", level="DEBUG") as logs:
            with self.assertRaises(AnalysisExecutionError) as caught:
                await execute_analysis_until_available(
                    _request(json.dumps({**_INPUT, "smiles": _PRIVATE})),
                    event_logging=ProviderEventLogging.load(),
                    implementation_ref="g01", analysis_kind_ref=self.analysis.analysis_kind_ref,
                    execution_attempt_ref="execution_attempt:sha256:" + "1" * 64,
                    provider_client=SimpleNamespace(report_attempt_progress=AsyncMock(side_effect=progress_receipt)),
                    analysis_processor=self.analysis,
                    report_availability=availability, wait_before_retry=retry,
                )
        self.assertEqual(caught.exception.reason, AnalysisExecutionFailureReason.PROCESSOR_EXCEPTION)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn(_PRIVATE, str(caught.exception) + "\n".join(logs.output))
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)
        availability.assert_not_awaited()
        retry.assert_not_awaited()

    async def test_timeout_is_indeterminate_and_joins_io_without_replay(self):
        self.reply = lambda request: None
        result, _ = await self._process()
        self.assertIsInstance(result, AnalysisIndeterminate)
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
        baseline, _ = await self._process()
        cap = len(baseline.canonical_result)
        for level, maximum, succeeds in (("max", cap, False), ("low", cap, True), ("low", cap - 1, False)):
            self.verbosity = level
            before = len(self.requests)
            with patch.object(processor, "MAX_RESULT_BYTES", maximum):
                result, _ = await self._process()
            self.assertEqual(len(self.requests), before + 1)
            if succeeds:
                self.assertIsInstance(result, AnalysisSucceeded)
                self.assertEqual(result.canonical_result, baseline.canonical_result)
            else:
                self.assertEqual(result, ClassifiedAnalysisFailure("result_too_large"))

    async def test_exact_provider_cap_and_one_byte_over_have_different_outcomes(self):
        baseline, _ = await self._process()
        full = parse_canonical_json_bytes(baseline.canonical_result)
        structure = full["prediction"]["projected_atom_mapped_cxsmiles"]
        empty_size = len(baseline.canonical_result) - len(structure.encode("utf-8"))
        for extra in (0, 1):
            padding = "x" * (processor.MAX_RESULT_BYTES - empty_size + extra)
            self.reply = lambda request: {
                **_response(request), "result": {
                    **_response(request)["result"], "projected_atom_mapped_cxsmiles": padding,
                },
            }
            result, _ = await self._process()
            if extra == 0:
                self.assertIsInstance(result, AnalysisSucceeded)
                self.assertEqual(len(result.canonical_result), processor.MAX_RESULT_BYTES)
            else:
                self.assertEqual(result, ClassifiedAnalysisFailure("result_too_large"))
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


def _request(text):
    """Bind synthetic structured text to the same facts as provider input reads."""

    raw = text.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="g01-test-attempt",
        job_input=VerifiedJobInput(
            identity=FeedInputFacts(
                job_ref="job:g01-test",
                input_schema_id=INPUT_SCHEMA,
                input_fingerprint="sha256:" + sha256(raw).hexdigest(),
                input_byte_length=len(raw),
            ),
            specification_bytes=text.encode("utf-8"),
        ),
    )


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
