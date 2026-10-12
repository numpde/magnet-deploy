"""Check private-peer protocol/state assertions, not checkpoint inference.

The copied peer imports installed G01 contracts. Fake HTTP streams exercise its
real canonical receipt writes, including write failure, while server shutdown
is intercepted. The opt-in native proof owns actual provider HTTPS and model
execution; these tests cannot establish either from authored responses.
"""

import importlib.util
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from magnet_provider.analysis_contract import ClassifiedAnalysisFailure
from magnet_provider.attempt_outcome import prepare_attempt_complete, prepare_attempt_fail
from magnet_provider.attempt_progress import AttemptProgressPhase, prepare_attempt_progress
from magnet_provider.attempt_start import prepare_attempt_start
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes


_PATH = Path("/reviewed-root/products/g01_local/provider/proof/provider_process_fixture.py")
_SPEC = importlib.util.spec_from_file_location("g01_peer_fixture", _PATH)
peer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = peer
_SPEC.loader.exec_module(peer)


class G01ProviderPeerTests(unittest.TestCase):
    def setUp(self):
        self.server = peer._Server(("127.0.0.1", 0))
        self.addCleanup(self.server.server_close)
        shutdown_patch = patch.object(self.server, "shutdown")
        self.shutdown = shutdown_patch.start()
        self.addCleanup(shutdown_patch.stop)
        self.handler = object.__new__(peer._Handler)
        self.handler.server = self.server
        self.handler.send_response = lambda status: self.statuses.append(status)
        self.handler.send_header = lambda *args: None
        self.handler.end_headers = lambda: None
        self.statuses = []
        self.server.hello_observed = True

    def exchange(self, method, path, body=b"", *, output=None):
        """Use real handlers/writes with controlled headers and byte streams."""

        self.statuses.clear()
        self.handler.path = path
        self.handler.headers = {
            "Host": "fixture", "Signature": "fixture", "Signature-Input": "fixture",
            "Content-Digest": "fixture", "Content-Type": "application/json", "Content-Length": str(len(body)),
        }
        self.handler.rfile = io.BytesIO(body)
        self.handler.wfile = io.BytesIO() if output is None else output
        getattr(self.handler, "do_" + method)()
        if self.statuses[-1] == 200 and output is None:
            return parse_canonical_json_bytes(self.handler.wfile.getvalue())
        return None

    def feed(self, attempted):
        return self.exchange("GET", "/provider/v1/jobs?" + urlencode({
            "analysis_kind_ref": peer.ANALYSIS_KIND_REF, "limit": "10",
            "has_provider_execution_attempt": "true" if attempted else "false",
        }))

    def start(self, job):
        prepared = prepare_attempt_start(job_ref=job.job_ref, provider_ref=peer._PROVIDER_REF,
                                         provider_attempt_key="attempt-" + job.job_ref)
        response = self.exchange("POST", "/provider/v1/execution-attempts/start", prepared.canonical_body)
        self.assertEqual(response["execution_attempt_ref"], job.attempt_ref)
        for phase in (AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING):
            progress = prepare_attempt_progress(execution_attempt_ref=job.attempt_ref, phase=phase, condition_code=None)
            self.exchange("PUT", f"/provider/v1/execution-attempts/{job.attempt_ref}/progress", progress.canonical_body)
        return prepared

    def complete_body(self, job):
        # Authored wire rows suffice for peer bookkeeping tests, not chemistry.
        result = canonical_json_bytes({
            "schema_id": peer.RESULT_SCHEMA_ID, "provider_attempt_key": job.attempt.provider_attempt_key,
            "model_input": job.model_input, "prediction": {
                "projected_atom_mapped_cxsmiles": "fixture", "h_atom_indices": [1], "c_atom_indices": [2],
            },
        })
        return prepare_attempt_complete(execution_attempt_ref=job.attempt_ref,
                                        result_schema_id=peer.RESULT_SCHEMA_ID, canonical_result=result).canonical_body

    def failure_body(self, job, *, kind="model_input_rejected"):
        policy = peer.IMPLEMENTATION.parse_failure_policy(peer.IMPLEMENTATION.failure_policy_path.read_bytes())
        failure = policy.resolve(ClassifiedAnalysisFailure(kind))
        return prepare_attempt_fail(execution_attempt_ref=job.attempt_ref,
                                    failure_code=failure.failure_code, failure_message=failure.failure_message).canonical_body

    def test_two_jobs_canonical_receipts_and_post_receipt_feed(self):
        self.assertEqual(self.feed(True)["jobs"], [])
        self.assertEqual([item["job_ref"] for item in self.feed(False)["jobs"]],
                         [job.job_ref for job in self.server.jobs])
        prediction, rejected = self.server.jobs
        self.start(prediction)
        response = self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(prediction))
        self.assertEqual(response["execution_attempt_ref"], prediction.attempt_ref)
        self.assertTrue(prediction.attempt.receipt_sent)
        self.assertFalse(self.server.completed)
        self.start(rejected)
        response = self.exchange("POST", "/provider/v1/execution-attempts/fail", self.failure_body(rejected))
        self.assertEqual(response["failure_code"], "input_rejected")
        self.assertNotIn(peer._PRIVATE_MARKER, response["failure_message"])
        self.assertFalse(self.server.completed)
        self.assertEqual(self.feed(False)["jobs"], [])
        self.assertTrue(self.server.completed)
        self.assertIsNone(self.server.failure)

    def test_inventory_and_point_reads_track_terminal_state(self):
        job = self.server.jobs[0]
        self.start(job)
        query = peer.render_execution_attempt_inventory_query(limit=peer.MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS).decode()
        path = "/provider/v1/execution-attempts?" + query
        item = self.exchange("GET", path)["attempts"][0]
        self.assertEqual(item["provider_attempt_key"], job.attempt.provider_attempt_key)
        self.assertEqual(item["state"], "in_progress")
        read_path = f"/provider/v1/execution-attempts/{job.attempt_ref}"
        self.assertEqual(self.exchange("GET", read_path)["job_state"], "open")
        self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(job))
        self.assertEqual(self.exchange("GET", path)["attempts"], [])
        snapshot = self.exchange("GET", read_path)
        self.assertEqual((snapshot["state"], snapshot["job_state"]), ("succeeded", "closed"))

    def test_failed_receipt_write_cannot_claim_delivery_or_quiescence(self):
        job = self.server.jobs[1]
        self.start(job)
        class BrokenOutput(io.BytesIO):
            def write(self, value):
                raise OSError("fixture connection lost")
        self.exchange("POST", "/provider/v1/execution-attempts/fail", self.failure_body(job), output=BrokenOutput())
        self.assertEqual(job.attempt.state, "failed")
        self.assertFalse(job.attempt.receipt_sent)
        self.assertEqual(self.server.failure, "invalid_post")
        self.assertFalse(self.server.completed)

    def test_private_failure_echo_is_rejected(self):
        job = self.server.jobs[1]
        self.start(job)
        body = prepare_attempt_fail(execution_attempt_ref=job.attempt_ref,
                                    failure_code="input_rejected", failure_message=peer._PRIVATE_MARKER).canonical_body
        self.exchange("POST", "/provider/v1/execution-attempts/fail", body)
        self.assertEqual(self.statuses[-1], 500)
        self.assertFalse(job.attempt.receipt_sent)
        self.assertEqual(job.attempt.state, "in_progress")

    def test_repeat_start_and_wrong_terminal_job_are_rejected(self):
        job = self.server.jobs[0]
        prepared = self.start(job)
        self.exchange("POST", "/provider/v1/execution-attempts/start", prepared.canonical_body)
        self.assertEqual(self.statuses[-1], 500)
        self.exchange("POST", "/provider/v1/execution-attempts/fail", self.failure_body(job))
        self.assertEqual(self.statuses[-1], 500)
        self.assertEqual(job.attempt.state, "in_progress")

    def recovery(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hold = Path(directory.name) / "replacement.hold"
        hold.touch()
        self.server.server_close()
        self.server = peer._Server(("127.0.0.1", 0), replacement_hold=hold)
        self.addCleanup(self.server.server_close)
        shutdown_patch = patch.object(self.server, "shutdown")
        shutdown_patch.start()
        self.addCleanup(shutdown_patch.stop)
        self.server.hello_observed = True
        self.handler.server = self.server
        return hold

    def test_recovery_requires_failure_receipt_and_host_release_before_prediction(self):
        hold = self.recovery()
        failed, prediction = self.server.jobs
        self.feed(True)
        self.assertEqual([item["job_ref"] for item in self.feed(False)["jobs"]], [failed.job_ref])
        self.start(failed)
        output = io.StringIO()
        with redirect_stdout(output):
            response = self.exchange("POST", "/provider/v1/execution-attempts/fail",
                                     self.failure_body(failed, kind="runner_execution_failed"))
        self.assertEqual(response["failure_code"], "runner_execution_failed")
        self.assertEqual(output.getvalue(), "event=failure_receipt_sent\n")
        self.assertEqual(self.feed(False)["jobs"], [])
        self.assertFalse(self.server.completed)
        hold.unlink()
        self.assertEqual([item["job_ref"] for item in self.feed(False)["jobs"]], [prediction.job_ref])
        self.start(prediction)
        self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(prediction))
        self.assertFalse(self.server.completed)
        self.assertEqual(self.feed(False)["jobs"], [])
        self.assertTrue(self.server.completed)

    def test_recovery_cannot_bypass_hold_or_unsent_failure_receipt(self):
        hold = self.recovery()
        failed, prediction = self.server.jobs
        self.assertFalse(self.server.visible(prediction))
        self.start(failed)
        failed.attempt.state = "failed"
        hold.unlink()
        self.assertFalse(self.server.visible(prediction))
        prepared = prepare_attempt_start(job_ref=prediction.job_ref, provider_ref=peer._PROVIDER_REF,
                                         provider_attempt_key="premature")
        self.exchange("POST", "/provider/v1/execution-attempts/start", prepared.canonical_body)
        self.assertEqual(self.statuses[-1], 500)
        self.assertIsNone(prediction.attempt)
