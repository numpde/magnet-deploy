"""Exercise installed G01 Job adaptation over real scripted socket frames.

These peers supply synthetic results, not chemistry or checkpoint inference.
The maintained runtime checker uses the same processor with the real worker.
"""

import asyncio
from hashlib import sha256
from importlib import metadata
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.analysis_contract import (
    AnalysisIndeterminate, AnalysisRequest, AnalysisSucceeded, ClassifiedAnalysisFailure,
)
from magnet_provider.analysis_execution import (
    AnalysisExecutionError, AnalysisExecutionFailureReason,
    execute_analysis_until_available,
)
from magnet_provider.attempt_progress import ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID, AttemptProgressPhase
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.runner_session import (
    RunnerSessionClosed, RunnerSessionError, abandon_runner_socket,
)
from magnet_provider.text_provenance import ProviderDiagnosticText, UserProvidedText
from magnet_provider_bindings.g_01_nmr_forward import processor
from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor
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
        self.analysis = AnalysisProcessor(
            analysis_kind_ref="g01_local_fixture", socket_path="/unused-fixture-socket",
            startup_timeout=1, request_timeout=0.5,
        )
        self.thread = threading.Thread(target=self._peer, daemon=True)
        self.thread.start()
        self.assertTrue(await self.analysis.ensure_ready())

    async def asyncTearDown(self):
        await self.analysis.aclose()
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

    async def test_shared_solvent_requests_both_heads_and_preserves_exact_strings(self):
        for solvent in ("CDCl3", "DMSO-d6", "  exact solvent label  "):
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
        self.assertEqual([request["request_id"] for request in self.requests], [1, 2, 3])
        self.assertEqual(set(self.requests[0]), {"schema_id", "request_id", "model_input"})

    async def test_malformed_input_rejects_without_any_transmission_or_private_text(self):
        inputs = (
            _PRIVATE, "null", "[]", "{}",
            '{"smiles":"private-input-or-diagnostic","smiles":"CCO","solvent":"CDCl3"}',
            '{"smiles":"CCO","solvent":"CDCl3","solvent":"DMSO-d6"}',
            json.dumps({**_INPUT, "extra": _PRIVATE}),
            json.dumps({"smiles": "CCO"}),
            json.dumps({"solvent": "CDCl3"}),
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
            '[' * 2000 + ']' * 2000,
        )
        for text in inputs:
            with self.subTest(text_shape=len(text)):
                result, phases = await self._process(text)
                self.assertEqual(result, ClassifiedAnalysisFailure("provider_input_rejected"))
                self.assertNotIn(_PRIVATE, repr(result))
                self.assertEqual(phases, [AttemptProgressPhase.PREPARING])
        self.assertEqual(self.requests, [])
        self.assertTrue(await self.analysis.ensure_ready())
        self.assertIsInstance((await self._process())[0], AnalysisSucceeded)
        self.assertEqual(self.requests[0]["request_id"], 1)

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
        diagnostic = "Cannot project G01 prediction result: numerical values must be finite."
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
        await self.analysis.interrupt()
        await self.analysis.aclose()
        self.assertEqual(self.client.fileno(), -1)
        self.assertEqual(len(self.requests), 1)

    async def test_exact_provider_cap_and_one_byte_over_have_different_outcomes(self):
        base_response = _response({"request_id": 1, "model_input": _MODEL_INPUT})
        base_response["result"]["projected_atom_mapped_cxsmiles"] = ""
        base_document = {
            "schema_id": processor.RESULT_SCHEMA_ID,
            "provider_attempt_key": "g01-test-attempt",
            "model_input": _MODEL_INPUT,
            "prediction": base_response["result"],
        }
        empty_size = len(canonical_json_bytes(base_document))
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
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(await self.analysis.ensure_ready())


class G01ProviderInstallationTests(unittest.TestCase):
    def test_provider_is_installed_without_scientific_or_interpreter_imports(self):
        files = metadata.distribution("magnet-runner-contract-g01").files
        self.assertIn("magnet_provider_bindings/g_01_nmr_forward/processor.py", {str(path) for path in files})
        self.assertTrue(Path(processor.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()))
        result = subprocess.run([
            sys.executable, "-B", "-P", "-c",
            "import sys\n"
            "for name in ('torch','torch_geometric','rdkit','omegaconf','numpy','inclusive','httpx','openai'):\n"
            "    sys.modules[name] = None\n"
            "from magnet_provider_bindings.g_01_nmr_forward.processor import AnalysisProcessor\n"
            "owner = AnalysisProcessor(analysis_kind_ref='g01_local_fixture', socket_path='/unused', startup_timeout=1, request_timeout=1)\n"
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
            job_ref="job:g01-test", input_fingerprint="sha256:" + sha256(raw).hexdigest(),
            input_byte_length=len(raw), specification_text=UserProvidedText(text),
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
