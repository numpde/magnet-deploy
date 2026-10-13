"""Check private-peer protocol/state assertions, not checkpoint inference.

The copied peer imports installed G01 contracts. Fake HTTP streams exercise its
real canonical receipt writes, including write failure, while server shutdown
is intercepted. The opt-in native proof owns actual provider HTTPS and model
execution; these tests cannot establish either from authored responses.
"""

import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from magnet_provider.analysis_contract import ClassifiedAnalysisFailure
from magnet_provider.attempt_outcome import prepare_attempt_complete, prepare_attempt_fail
from magnet_provider.attempt_progress import AttemptProgressPhase, prepare_attempt_progress
from magnet_provider.attempt_start import prepare_attempt_start
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.text_provenance import ProviderDiagnosticText


_PATH = Path("/reviewed-root/products/g01_local/provider/proof/provider_process_fixture.py")
_SPEC = importlib.util.spec_from_file_location("g01_peer_fixture", _PATH)
peer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = peer
_SPEC.loader.exec_module(peer)


class G01ProviderPeerTests(unittest.TestCase):
    def test_scripted_http_interpreter_requires_exact_source_and_route(self):
        """Exercise authored HTTP replies, not model extraction accuracy."""

        interpreter = peer._OpenAIServer(("127.0.0.1", 0), self.server)
        self.addCleanup(interpreter.server_close)
        handler = object.__new__(peer._OpenAIHandler)
        handler.server = interpreter
        statuses = []
        handler.send_response = statuses.append
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        job = self.server.jobs[0]
        for source, key, expected in (
            (job.raw_input.decode("utf-8"), "fixture-g01", 200),
            ("private-unknown-source", "fixture-g01", 500),
            (job.raw_input.decode("utf-8"), "wrong-key", 500),
        ):
            body = json.dumps({"model": "scripted-g01", "messages": [
                {"role": "system", "content": "fixture policy"},
                {"role": "user", "content": "fixture capability"},
                {"role": "user", "content": source},
            ]}).encode()
            handler.path = "/v1/chat/completions"
            handler.headers = {"Authorization": "Bearer " + key, "Content-Length": str(len(body))}
            handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
            handler.do_POST()
            self.assertEqual(statuses[-1], expected)
            if expected == 200:
                reply = parse_canonical_json_bytes(handler.wfile.getvalue())
                tool = reply["choices"][0]["message"]["tool_calls"][0]["function"]
                self.assertEqual(tool["name"], "submit_interpretation")
                self.assertEqual(json.loads(tool["arguments"])["value"], job.job_input)
            else:
                self.assertEqual(handler.wfile.getvalue(), b"")

    def test_public_job_input_and_model_provenance_have_distinct_shapes(self):
        for supplied in self.server.jobs:
            public = supplied.job_input
            self.assertEqual(set(public), {"smiles", "solvent"})
            self.assertEqual(supplied.raw_input.decode("utf-8"),
                             f'SMILES: {public["smiles"]}\nSolvent: {public["solvent"]}\n')
            self.assertEqual(supplied.model_input, {
                "smiles": public["smiles"],
                "h_solvent": public["solvent"],
                "c_solvent": public["solvent"],
            })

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

    def exchange(self, method, path, body=b"", *, output=None, headers=None):
        """Use real handlers/writes with controlled headers and byte streams."""

        self.statuses.clear()
        self.handler.path = path
        self.handler.headers = {
            "Host": "fixture", "Signature": "fixture", "Signature-Input": "fixture",
            "Content-Digest": "fixture", "Content-Type": "application/json", "Content-Length": str(len(body)),
        }
        self.handler.headers.update(headers or {})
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
        failure = policy.resolve(ClassifiedAnalysisFailure(
            kind, ProviderDiagnosticText(
                peer._MODEL_REJECTION_DIAGNOSTIC if kind == "model_input_rejected" else peer._PROJECTION_FAILURE_DIAGNOSTIC,
            ) if kind in {"model_input_rejected", "runner_execution_failed"} else None,
        ))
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

    def named_replacement(self):
        """Create one named-scenario peer with the existing test socket lifetime."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        root.joinpath("next-job.hold").touch()
        self.server.server_close()
        self.server = peer._Server(("127.0.0.1", 0), scenario=peer._Scenario.NAMED_REPLACEMENT, directory=root)
        self.addCleanup(self.server.server_close)
        shutdown_patch = patch.object(self.server, "shutdown")
        self.shutdown = shutdown_patch.start()
        self.addCleanup(shutdown_patch.stop)
        self.server.hello_observed = True
        self.handler.server = self.server
        return root

    def test_named_replacement_waits_for_host_release_and_two_receipts(self):
        """Check peer gates with authored results, not model/image replacement."""
        root = self.named_replacement()
        hold = root / "next-job.hold"
        with redirect_stdout(io.StringIO()) as output:
            first, second = self.server.jobs
            self.assertEqual(first.raw_input, second.raw_input)
            self.assertNotEqual(first.job_ref, second.job_ref)
            self.assertNotEqual(first.attempt_ref, second.attempt_ref)
            self.assertEqual(self.feed(True)["jobs"], [])
            self.assertEqual([row["job_ref"] for row in self.feed(False)["jobs"]], [first.job_ref])
            self.start(first)
            self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(first))
            self.assertEqual(self.feed(True)["jobs"], [])
            self.assertFalse(self.server.named_first_job_quiescent)
            self.assertEqual(self.feed(False)["jobs"], [])
            self.assertEqual(self.feed(False)["jobs"], [])
            self.assertTrue(self.server.named_first_job_quiescent)
            self.assertFalse(self.server.completed)
            self.shutdown.assert_not_called()
            hold.unlink()
            self.assertEqual([row["job_ref"] for row in self.feed(False)["jobs"]], [second.job_ref])
            self.start(second)
            self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(second))
            self.assertFalse(self.server.completed)
            self.assertEqual(self.feed(False)["jobs"], [])
            self.assertTrue(self.server.completed)
            self.assertIsNone(self.server.failure)
            self.assertEqual(output.getvalue().count("event=named_first_job_quiescent"), 1)
            self.assertIn("event=named_before_replacement_receipt_sent", output.getvalue())
            self.assertIn("event=named_after_replacement_receipt_sent", output.getvalue())

    def test_named_replacement_early_release_cannot_certify_first_quiescence(self):
        """Final receipts cannot substitute for the held-Job feed observation."""
        root = self.named_replacement()

        def release_before_empty_feed():
            self.feed(True)
            self.feed(False)
            first, second = self.server.jobs
            self.start(first)
            self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(first))
            root.joinpath("next-job.hold").unlink()
            self.start(second)
            self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(second))
            self.feed(False)

        with patch.object(peer, "_Server", return_value=self.server), patch.object(peer.ssl, "SSLContext") as context, \
                patch.object(self.server, "serve_forever", side_effect=release_before_empty_feed), \
                redirect_stdout(io.StringIO()) as output:
            context.return_value.wrap_socket.return_value = self.server.socket
            self.assertEqual(peer._serve(root, scenario=peer._Scenario.NAMED_REPLACEMENT), 1)
        self.assertTrue(self.server.completed)
        self.assertFalse(self.server.named_first_job_quiescent)
        self.assertIn("both terminal receipts were sent", output.getvalue())
        self.assertNotIn("quiescence OK", output.getvalue())

    def test_private_tls_certificate_covers_named_localhost_route(self):
        """Require the same hostname checked by the public localhost modifier."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            peer._initialize(root)
            certificate = peer.x509.load_pem_x509_certificate((root / "peer/server.crt").read_bytes())
            names = certificate.extensions.get_extension_for_class(peer.x509.SubjectAlternativeName).value
            self.assertIn("nmr.localhost", names.get_values_for_type(peer.x509.DNSName))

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
        self.server = peer._Server(("127.0.0.1", 0), scenario=peer._Scenario.PROJECTION_RECOVERY,
                                   directory=Path(directory.name))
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

    def terminal_replay(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        for name in ("terminal-replay.hold", "next-job.hold"):
            (root / name).touch()
        self.server.server_close()
        self.server = peer._Server(("127.0.0.1", 0), scenario=peer._Scenario.TERMINAL_REPLAY, directory=root)
        self.addCleanup(self.server.server_close)
        shutdown_patch = patch.object(self.server, "shutdown")
        shutdown_patch.start()
        self.addCleanup(shutdown_patch.stop)
        self.server.hello_observed = True
        self.handler.server = self.server
        return root

    def signed_headers(self, nonce):
        # Authored header values prove freshness gates, not cryptographic validity.
        return {"Signature-Input": f'sig=("@method");nonce="{nonce * 22}"', "Signature": f"sig=:{nonce}:"}

    def commit_lost_receipt(self):
        first = self.server.jobs[0]
        self.start(first)
        body = self.complete_body(first)
        output = io.StringIO()
        with redirect_stdout(output):
            self.exchange("POST", "/provider/v1/execution-attempts/complete", body, headers=self.signed_headers("a"))
        self.assertEqual(self.statuses[-1], 502)
        self.assertEqual(first.attempt.state, "succeeded")
        self.assertFalse(first.attempt.receipt_sent)
        self.assertIn("command_fingerprint=sha256:" + peer.sha256(body).hexdigest(), output.getvalue())
        self.assertNotIn("canonical_result", output.getvalue())
        self.assertNotIn("Signature", output.getvalue())
        return first, body

    def test_terminal_replay_is_gated_exact_and_fresh_before_next_job(self):
        root = self.terminal_replay()
        self.feed(True)
        self.assertEqual(len(self.feed(False)["jobs"]), 1)
        first, body = self.commit_lost_receipt()
        self.exchange("POST", "/provider/v1/execution-attempts/complete", body, headers=self.signed_headers("b"))
        self.assertEqual(self.statuses[-1], 503)
        self.assertFalse(first.attempt.receipt_sent)
        root.joinpath("terminal-replay.hold").unlink()
        with redirect_stdout(io.StringIO()):
            response = self.exchange("POST", "/provider/v1/execution-attempts/complete", body, headers=self.signed_headers("c"))
        self.assertTrue(response["replayed"])
        self.assertEqual(response["analysis_result_ref"], self.server.committed_completion.receipt["analysis_result_ref"])
        self.assertEqual(self.feed(False)["jobs"], [])
        self.assertFalse(self.server.completed)
        root.joinpath("next-job.hold").unlink()
        self.assertEqual([item["job_ref"] for item in self.feed(False)["jobs"]], [peer._NEXT_JOB])
        second = self.server.jobs[1]
        self.start(second)
        self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(second))
        self.feed(False)
        self.assertTrue(self.server.completed)

    def test_terminal_replay_refuses_changed_bytes_and_reused_nonce(self):
        for changed_body in (False, True):
            with self.subTest(changed_body=changed_body):
                root = self.terminal_replay()
                first, body = self.commit_lost_receipt()
                root.joinpath("terminal-replay.hold").unlink()
                headers = self.signed_headers("b")
                if changed_body:
                    changed = parse_canonical_json_bytes(body)
                    changed["result_schema_id"] = "fixture.changed.v1"
                    body = canonical_json_bytes(changed)
                else:
                    headers = {"Signature-Input": self.signed_headers("a")["Signature-Input"] + ";created=2",
                               "Signature": "sig=:different:"}
                self.exchange("POST", "/provider/v1/execution-attempts/complete",
                              body, headers=headers)
                self.assertEqual(self.statuses[-1], 500)
                self.assertFalse(first.attempt.receipt_sent)

    def test_terminal_retry_progress_is_nonmutating_refusal_on_closed_attempt(self):
        self.terminal_replay()
        first, _ = self.commit_lost_receipt()
        progress = prepare_attempt_progress(execution_attempt_ref=first.attempt_ref,
                                            phase=AttemptProgressPhase.RUNNING,
                                            condition_code=peer.terminal_report_condition("retrying"))
        self.exchange("PUT", f"/provider/v1/execution-attempts/{first.attempt_ref}/progress", progress.canonical_body)
        self.assertEqual(self.statuses[-1], 409)
        self.assertEqual(tuple(first.attempt.progress), peer._EXPECTED_PROGRESS)
        self.assertEqual(first.attempt.state, "succeeded")
        self.assertFalse(first.attempt.receipt_sent)
        self.assertIsNone(self.server.failure)

    def test_journal_witness_checks_actual_pending_and_confirmed_receipts_read_only(self):
        root = self.terminal_replay()
        first, body = self.commit_lost_receipt()
        command = peer.restore_attempt_complete(body)
        journal = root / "journal"
        store = peer.TerminalOutbox(journal, binding="https://fixture:8443|" + peer._PROVIDER_REF)
        self.addCleanup(store.close)
        store.retain(first.attempt.provider_attempt_key, command)
        store.bind_job(first.attempt.provider_attempt_key, first.job_ref)
        store.begin_send(first.attempt.provider_attempt_key)
        store.close()
        fingerprint = "sha256:" + peer.sha256(body).hexdigest()
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(peer._check_journal(journal, confirmed=False, fingerprint=fingerprint), 0)
            self.assertEqual(peer._check_journal(journal, confirmed=True, fingerprint=fingerprint), 1)
        self.assertNotIn("canonical_result", output.getvalue())
        store = peer.TerminalOutbox(journal, binding="https://fixture:8443|" + peer._PROVIDER_REF)
        self.addCleanup(store.close)
        root.joinpath("terminal-replay.hold").unlink()
        with redirect_stdout(io.StringIO()):
            self.exchange("POST", "/provider/v1/execution-attempts/complete", body, headers=self.signed_headers("b"))
        store.confirm(first.attempt.provider_attempt_key, command, self.handler.wfile.getvalue())
        root.joinpath("next-job.hold").unlink()
        second = self.server.jobs[1]
        self.start(second)
        second_body = self.complete_body(second)
        second_command = peer.restore_attempt_complete(second_body)
        store.retain(second.attempt.provider_attempt_key, second_command)
        store.bind_job(second.attempt.provider_attempt_key, second.job_ref)
        self.exchange("POST", "/provider/v1/execution-attempts/complete", second_body)
        receipt = parse_canonical_json_bytes(self.handler.wfile.getvalue())
        store.confirm(second.attempt.provider_attempt_key, second_command, canonical_json_bytes(receipt))
        store.close()
        before = (journal / "terminal.sqlite3").read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(peer._check_journal(journal, confirmed=True, fingerprint=fingerprint), 0)
            self.assertEqual(peer._check_journal(journal, confirmed=True, fingerprint="sha256:" + "0" * 64), 1)
        self.assertEqual((journal / "terminal.sqlite3").read_bytes(), before)

    def test_journal_cleanup_failure_is_safe_and_does_not_mask_cancellation(self):
        store = Mock()
        store.records.side_effect = ValueError(peer._PRIVATE_MARKER)
        store.close.side_effect = RuntimeError(peer._PRIVATE_MARKER)
        output = io.StringIO()
        with patch.object(peer, "TerminalOutbox", return_value=store), redirect_stdout(output):
            self.assertEqual(peer._check_journal(Path("/unused"), confirmed=False, fingerprint="sha256:" + "0" * 64), 1)
        self.assertIn("cleanup failed", output.getvalue())
        self.assertNotIn(peer._PRIVATE_MARKER, output.getvalue())
        store.records.side_effect = KeyboardInterrupt
        with patch.object(peer, "TerminalOutbox", return_value=store), redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            peer._check_journal(Path("/unused"), confirmed=False, fingerprint="sha256:" + "0" * 64)

    def start_replay(self):
        root = self.terminal_replay()
        root.joinpath("terminal-replay.hold").unlink()
        root.joinpath("start-replay.hold").touch()
        self.server.server_close()
        self.server = peer._Server(("127.0.0.1", 0), scenario=peer._Scenario.START_REPLAY, directory=root)
        self.addCleanup(self.server.server_close)
        shutdown_patch = patch.object(self.server, "shutdown")
        shutdown_patch.start()
        self.addCleanup(shutdown_patch.stop)
        self.handler.server = self.server
        self.server.hello_observed = True
        first = self.server.jobs[0]
        command = prepare_attempt_start(job_ref=first.job_ref, provider_ref=peer._PROVIDER_REF,
                                         provider_attempt_key="attempt-" + first.job_ref)
        with redirect_stdout(io.StringIO()):
            self.exchange("POST", "/provider/v1/execution-attempts/start", command.canonical_body,
                          headers=self.signed_headers("a"))
        self.assertEqual(self.statuses[-1], 502)
        self.assertEqual(first.attempt.state, "in_progress")
        self.assertEqual(first.attempt.progress, [])
        return root, first, command

    def test_start_replay_wait_releases_lock_and_host_release_admits_same_attempt(self):
        root, first, command = self.start_replay()
        waiting = threading.Event()
        original_wait = self.server.start_replay_condition.wait
        errors = []
        def wait(timeout):
            waiting.set()
            return original_wait(timeout)
        def replay():
            try:
                self.exchange("POST", "/provider/v1/execution-attempts/start", command.canonical_body,
                              headers=self.signed_headers("b"))
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=replay, daemon=True)
        with patch.object(self.server.start_replay_condition, "wait", side_effect=wait), redirect_stdout(io.StringIO()):
            thread.start()
            try:
                self.assertTrue(waiting.wait(1))
                with self.server.lock:
                    self.assertIs(self.server.start_replay.phase, peer._StartReplayPhase.WAITING)
                    self.assertEqual(self.statuses, [])
                    root.joinpath("start-replay.hold").unlink()
                    self.server.start_replay_condition.notify_all()
            finally:
                root.joinpath("start-replay.hold").unlink(missing_ok=True)
                thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        response = parse_canonical_json_bytes(self.handler.wfile.getvalue())
        self.assertEqual(response["execution_attempt_ref"], first.attempt_ref)
        self.assertTrue(response["replayed"])
        self.assertEqual(response["state"], "in_progress")
        self.assertIs(self.server.start_replay.phase, peer._StartReplayPhase.RECEIPT_SENT)
        for phase in (AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING):
            progress = prepare_attempt_progress(execution_attempt_ref=first.attempt_ref, phase=phase, condition_code=None)
            self.exchange("PUT", f"/provider/v1/execution-attempts/{first.attempt_ref}/progress", progress.canonical_body)
        with redirect_stdout(io.StringIO()):
            self.exchange("POST", "/provider/v1/execution-attempts/complete", self.complete_body(first))
        self.assertFalse(self.server.visible(self.server.jobs[1]))
        root.joinpath("next-job.hold").unlink()
        self.assertTrue(self.server.visible(self.server.jobs[1]))

    def test_start_replay_rejects_changed_key_and_reused_nonce(self):
        for fault in ("key", "nonce"):
            with self.subTest(fault=fault):
                root, first, command = self.start_replay()
                root.joinpath("start-replay.hold").unlink()
                body, headers = command.canonical_body, self.signed_headers("b")
                if fault == "key":
                    changed = parse_canonical_json_bytes(body)
                    changed["provider_attempt_key"] = "different-key"
                    body = canonical_json_bytes(changed)
                else:
                    headers = self.signed_headers("a")
                    headers["Signature-Input"] += ";created=2"
                    headers["Signature"] = "sig=:different:"
                self.exchange("POST", "/provider/v1/execution-attempts/start", body, headers=headers)
                self.assertEqual(self.statuses[-1], 500)
                self.assertEqual(first.attempt.progress, [])
                self.assertIsNot(self.server.start_replay.phase, peer._StartReplayPhase.RECEIPT_SENT)

    def test_start_replay_claim_excludes_concurrent_third_request(self):
        root, first, command = self.start_replay()
        waiting = threading.Event()
        original_wait = self.server.start_replay_condition.wait
        errors = []
        def wait(timeout):
            waiting.set()
            return original_wait(timeout)
        def replay():
            try:
                self.exchange("POST", "/provider/v1/execution-attempts/start", command.canonical_body,
                              headers=self.signed_headers("b"))
            except BaseException as error:
                errors.append(error)
        third = object.__new__(peer._Handler)
        third.__dict__.update(self.handler.__dict__)
        third.path = "/provider/v1/execution-attempts/start"
        third.headers = {
            **self.signed_headers("c"), "Host": "fixture", "Content-Type": "application/json",
            "Content-Length": str(len(command.canonical_body)), "Content-Digest": "fixture",
        }
        third.rfile = io.BytesIO(command.canonical_body)
        third.wfile = io.BytesIO()
        statuses = []
        third.send_response = statuses.append
        thread = threading.Thread(target=replay, daemon=True)
        with patch.object(self.server.start_replay_condition, "wait", side_effect=wait), redirect_stdout(io.StringIO()):
            thread.start()
            try:
                self.assertTrue(waiting.wait(1))
                third.do_POST()
                self.assertEqual(statuses, [500])
                self.assertIs(self.server.start_replay.phase, peer._StartReplayPhase.WAITING)
                self.assertEqual(self.statuses, [])
                self.assertIsNotNone(first.attempt)
                self.assertIsNone(self.server.jobs[1].attempt)
                self.assertEqual(self.server.failure, "invalid_post")
            finally:
                with self.server.lock:
                    root.joinpath("start-replay.hold").unlink(missing_ok=True)
                    self.server.start_replay_condition.notify_all()
                thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.statuses, [200])
        self.assertTrue(parse_canonical_json_bytes(self.handler.wfile.getvalue())["replayed"])

    def test_prediction_only_scenarios_reject_failure_without_terminal_mutation(self):
        for scenario in (peer._Scenario.START_REPLAY, peer._Scenario.TERMINAL_REPLAY, peer._Scenario.NAMED_REPLACEMENT):
            with self.subTest(scenario=scenario):
                if scenario is peer._Scenario.START_REPLAY:
                    self.start_replay()
                elif scenario is peer._Scenario.TERMINAL_REPLAY:
                    self.terminal_replay()
                else:
                    self.named_replacement()
                job = self.server.jobs[1]
                # Seed admission bookkeeping only; this does not execute inference.
                job.attempt = peer._Attempt("attempt-" + job.job_ref)
                job.attempt.progress.extend(peer._EXPECTED_PROGRESS)
                with redirect_stdout(io.StringIO()):
                    self.exchange("POST", "/provider/v1/execution-attempts/fail", self.failure_body(job))
                self.assertEqual(self.statuses, [500])
                self.assertEqual(self.server.failure, "invalid_post")
                self.assertEqual(job.attempt.state, "in_progress")
                self.assertFalse(job.attempt.receipt_sent)

    def test_start_replay_timeout_and_progress_before_receipt_fail_safely(self):
        root, first, command = self.start_replay()
        with patch.object(peer.time, "monotonic", side_effect=(0, 21)), redirect_stdout(io.StringIO()):
            self.exchange("POST", "/provider/v1/execution-attempts/start", command.canonical_body,
                          headers=self.signed_headers("b"))
        self.assertEqual(self.statuses[-1], 500)
        progress = prepare_attempt_progress(execution_attempt_ref=first.attempt_ref,
                                            phase=AttemptProgressPhase.PREPARING, condition_code=None)
        self.exchange("PUT", f"/provider/v1/execution-attempts/{first.attempt_ref}/progress", progress.canonical_body)
        self.assertEqual(self.statuses[-1], 500)
        self.assertEqual(first.attempt.progress, [])
