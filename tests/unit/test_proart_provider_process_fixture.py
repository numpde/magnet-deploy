"""Check the combined peer's assertions with authored results, not inference.

Real handler writes exercise canonical receipts and per-lane progress. Only the
maintained native runtime lane can establish HTTPS composition and model load.
"""

import importlib.util
import io
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from provider_core.adapters.nmr.v1.attempt_request import complete_body
from magnet_provider.attempt_progress import AttemptProgressPhase
from provider_core.adapters.nmr.v1.attempt_request import progress_body
from provider_core.adapters.nmr.v1.attempt_request import start_body
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.provider_process import _read_configured_hello_offerings
from provider_core.adapters.nmr.v1.hello import hello_body
from magnet_provider_products.proart import PRODUCT
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2 as parse_e02
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v2 import parse_binding_config_v2 as parse_g01


_PATH = Path("/reviewed-root/products/proart/provider/proof/provider_process_fixture.py")
_SPEC = importlib.util.spec_from_file_location("proart_peer_fixture", _PATH)
peer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = peer
_SPEC.loader.exec_module(peer)

_ROUTE_SPEC = importlib.util.spec_from_file_location(
    "provider_route_fixture", "/test-suites/integration/provider_route_fixture.py",
)
route_fixture = importlib.util.module_from_spec(_ROUTE_SPEC)
_ROUTE_SPEC.loader.exec_module(route_fixture)


class ProArtProviderPeerTests(unittest.TestCase):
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

    def exchange(self, method, path, body=b"", *, output=None):
        """Use real handlers and receipt writes without a network peer."""
        self.statuses.clear()
        self.handler.path = path
        self.handler.headers = {
            "Host": "fixture", "Signature": "fixture", "Signature-Input": "fixture",
            "Content-Digest": "fixture", "Content-Type": "application/json",
            "Content-Length": str(len(body)),
        }
        self.handler.rfile = io.BytesIO(body)
        self.handler.wfile = io.BytesIO() if output is None else output
        getattr(self.handler, "do_" + method)()
        if self.statuses[-1] == 200 and output is None:
            return parse_canonical_json_bytes(self.handler.wfile.getvalue())
        return None

    def feed(self, job, attempted):
        return self.exchange("GET", "/provider/v1/jobs?" + urlencode({
            "analysis_kind_ref": job.implementation.identity.analysis_kind_ref,
            "limit": "10", "has_provider_execution_attempt": "true" if attempted else "false",
        }))

    def test_each_lane_accepts_fresh_only_first_feed(self):
        for job in self.server.jobs:
            with self.subTest(job=job.job_ref):
                page = self.feed(job, False)
                self.assertIsNotNone(page)
                self.assertFalse(page["has_provider_execution_attempt"])
                self.assertEqual(page["jobs"][0]["job_ref"], job.job_ref)

    def start(self, job):
        self.assertEqual(self.feed(job, False)["jobs"][0]["job_ref"], job.job_ref)
        command = start_body(job_ref=job.job_ref, provider_attempt_key="attempt-" + job.job_ref)
        response = self.exchange("POST", "/provider/v1/execution-attempts/start", command)
        self.assertEqual(response["execution_attempt_ref"], job.attempt_ref)
        for phase in (AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING):
            progress = progress_body(phase.value, None)
            self.exchange("PUT", f"/provider/v1/execution-attempts/{job.attempt_ref}/progress",
                          progress)

    def result(self, job):
        """Supply only an authored envelope; no fake result proves model quality."""
        value = {
            "schema_id": job.implementation.result_schema_id,
            "provider_attempt_key": job.provider_attempt_key, "model_input": job.wire_input,
        }
        ref = job.implementation.identity.implementation_ref
        if ref == "g01":
            value["prediction"] = {"projected_atom_mapped_cxsmiles": "authored fixture",
                                   "h_atom_indices": [1], "h_shifts_ppm": ["1"],
                                   "h_reported_j_candidates_hz": [["1"] * 8],
                                   "h_reported_j_count_probabilities": [["0"] * 9],
                                   "h_multiplicity": ["s"],
                                   "c_atom_indices": [0], "c_shifts_ppm": ["1"]}
        else:
            config = peer._INTERPRETER_CONFIGURATIONS[ref]
            value["interpretation"] = {
                "attempted_configuration_ids": [config["configuration_id"]],
                "configuration_id": config["configuration_id"], "model": config["model"],
            }
            value["candidates"] = [{"smiles": "CCO", "log_probability": -1.25,
                                     "token_ids": [3, 4, 2, 0], "tokens": ["C", "C", "O"],
                                     "token_count": 4, "terminated": True}]
        return value

    def complete(self, job, *, value=None, output=None):
        body = complete_body(
            job.attempt_ref,
            job.implementation.result_schema_id,
            json.dumps(self.result(job) if value is None else value,
                                        allow_nan=False, ensure_ascii=False).encode("utf-8"),
        )
        return self.exchange("POST", "/provider/v1/execution-attempts/complete",
                             body, output=output)

    def test_initializer_configures_exact_three_lanes_and_one_native_hello(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            peer._initialize(root)
            frozen_policy = root / "provider/process-v1-7.toml"
            route_fixture.prepare_route(
                root / "provider/provider.toml", frozen_policy,
                root / "provider/route.compose.json",
                network_id="a" * 64, fixture_ip="192.0.2.7",
                image="sha256:" + "b" * 64, project="magnet-proof-proart-unit",
            )
            configured = PRODUCT.configure(frozen_policy.read_bytes())
            self.assertEqual(configured.config_schema_id, "magnet.provider.process.config.v1-7")
            self.assertEqual(tuple(lane.implementation for lane in configured.lanes), PRODUCT.implementations)
            self.assertEqual({p.name for p in (root / "provider/implementations").iterdir()},
                             {"e01.toml", "e02.toml", "g01.toml"})
            self.assertEqual({p.name for p in (root / "provider/secrets").iterdir()}, {"e01", "e02", "g01"})
            for ref, parser in (("e01", parse_e01_binding_config_v2),
                                ("e02", parse_e02), ("g01", parse_g01)):
                parser((root / f"provider/implementations/{ref}.toml").read_bytes())
            hello = hello_body(
                display_name=configured.shared.hello_display_name,
                description=configured.shared.hello_description,
                analysis_offerings=_read_configured_hello_offerings(configured),
            )
            response = self.exchange("POST", "/provider/v1/hello", hello)
            self.assertEqual(response["provider_ref"], peer._PROVIDER_REF)
            self.assertTrue(self.server.hello_observed)

    def test_all_three_receipts_and_drained_feeds_are_required(self):
        self.server.hello_observed = True
        for index, job in enumerate(self.server.jobs):
            self.start(job)
            self.complete(job)
            self.assertTrue(job.receipt_sent)
            self.assertFalse(self.server.completed)
            self.assertEqual(self.feed(job, False)["jobs"], [])
            self.assertEqual(self.server.completed, index == 2)

    def test_drained_peer_remains_available_until_host_releases_it(self):
        self.server.hello_observed = True
        for job in self.server.jobs:
            job.receipt_sent = True
            job.drained = True
        with patch.object(peer.threading, "Thread") as background, patch("builtins.print") as output:
            self.server.finish_if_drained()
        self.assertTrue(self.server.completed)
        background.assert_not_called()
        output.assert_called_once_with("event=proart_jobs_drained", flush=True)

    def test_three_completions_without_hello_do_not_finish(self):
        for job in self.server.jobs:
            self.start(job)
            self.complete(job)
            self.feed(job, False)
        self.assertFalse(self.server.completed)

    def test_wrong_result_input_fails_privately(self):
        job = self.server.jobs[1]
        self.start(job)
        value = self.result(job)
        value["model_input"] = {"private-marker": "do not publish"}
        self.complete(job, value=value)
        self.assertEqual(self.statuses[-1], 500)
        self.assertEqual(self.server.failure, "invalid_server_a_post")
        self.assertNotIn(b"private-marker", self.handler.wfile.getvalue())
        self.assertFalse(job.receipt_sent)

    def test_scripted_interpreter_selects_each_exact_credential_and_model(self):
        interpreter = peer._OpenAIServer(("127.0.0.1", 0), self.server)
        self.addCleanup(interpreter.server_close)
        self.handler = object.__new__(peer._OpenAIHandler)
        self.handler.server = interpreter
        self.handler.send_response = lambda status: self.statuses.append(status)
        self.handler.send_header = lambda *args: None
        self.handler.end_headers = lambda: None
        for job in self.server.jobs:
            ref = job.implementation.identity.implementation_ref
            config = peer._INTERPRETER_CONFIGURATIONS[ref]
            body = json.dumps({"model": config["model"], "messages": [
                {"role": "system", "content": "fixture policy"},
                {"role": "user", "content": "fixture capability"},
                {"role": "user", "content": job.input.decode("utf-8")},
            ]}).encode()
            self.handler.path = "/v1/chat/completions"
            self.handler.headers = {"Authorization": "Bearer " + config["api_key"],
                                    "Content-Length": str(len(body))}
            self.handler.rfile = io.BytesIO(body)
            self.handler.wfile = io.BytesIO()
            self.handler.do_POST()
            self.assertEqual(self.statuses[-1], 200)
            reply = parse_canonical_json_bytes(self.handler.wfile.getvalue())
            tool = reply["choices"][0]["message"]["tool_calls"][0]["function"]
            self.assertEqual(tool["name"], "submit_interpretation")
            self.assertEqual(json.loads(tool["arguments"])["value"], job.semantic_input)
        for model in (peer._INTERPRETER_CONFIGURATIONS["e01"]["model"], peer._INTERPRETER_CONFIGURATIONS["e02"]["model"], "private-unknown-model"):
            body = json.dumps({"model": model, "messages": [
                {"role": "system", "content": "fixture policy"},
                {"role": "user", "content": "fixture capability"},
                {"role": "user", "content": "private-unknown-source"},
            ]}).encode()
            self.handler.headers = {"Authorization": "Bearer fixture-e01",
                                    "Content-Length": str(len(body))}
            self.handler.rfile = io.BytesIO(body)
            self.handler.wfile = io.BytesIO()
            self.handler.do_POST()
            self.assertEqual(self.statuses[-1], 500)
            self.assertEqual(self.server.failure, "invalid_interpreter_post")
            self.assertNotIn(b"private-unknown-model", self.handler.wfile.getvalue())
            self.assertNotIn(b"private-unknown-source", self.handler.wfile.getvalue())

    def test_duplicate_start_is_rejected(self):
        job = self.server.jobs[0]
        self.start(job)
        command = start_body(job_ref=job.job_ref, provider_attempt_key=job.provider_attempt_key)
        self.exchange("POST", "/provider/v1/execution-attempts/start", command)
        self.assertEqual(self.statuses[-1], 500)
        self.assertEqual(self.server.failure, "invalid_server_a_post")

    def test_missing_g01_prediction_values_cannot_complete(self):
        job = self.server.jobs[2]
        self.start(job)
        value = self.result(job)
        del value["prediction"]["h_shifts_ppm"]
        self.complete(job, value=value)
        self.assertEqual(self.statuses[-1], 500)
        self.assertFalse(job.succeeded)
        self.assertFalse(job.receipt_sent)

    def test_inverse_scientific_fields_are_opaque_to_completion_peer(self):
        for job in self.server.jobs[:2]:
            self.start(job)
            value = self.result(job)
            value["candidates"][0]["additional_science"] = 0.125
            exact = json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
            receipt = self.complete(job, value=value)
            self.assertEqual(self.statuses[-1], 200)
            self.assertTrue(job.receipt_sent)
            self.assertEqual(receipt["result_fingerprint"], "sha256:" + sha256(exact).hexdigest())

    def test_failed_receipt_write_cannot_finish_campaign(self):
        class BrokenStream:
            def write(self, raw):
                raise OSError("private write failure")

        job = self.server.jobs[2]
        self.start(job)
        with self.assertRaises(OSError):
            self.complete(job, output=BrokenStream())
        self.assertTrue(job.succeeded)
        self.assertFalse(job.receipt_sent)
        self.assertFalse(self.server.completed)


if __name__ == "__main__":
    unittest.main()
