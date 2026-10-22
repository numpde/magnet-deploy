"""Prove G01 checker framing and control flow with scripted session frames.

The attachment helper is replaced with a socket pair: readiness, endpoint trust,
chemistry, checkpoint loading and supervisor lifetime are not established here.
Shell probes establish pre-execution diagnostics, not artifact verification.
The isolated host retirement gate checks status/log evidence combinations,
not live supervisor chronology, receipt delivery or container replacement.
"""

from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
import io
import os
import re
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider.runner_session import RunnerSessionClosed, abandon_runner_socket
from magnet_provider_bindings.g_01_nmr_forward import processor as _PROCESSOR
from magnet_provider_bindings.g_01_nmr_forward.runner import Runner
from magnet_runner_contracts.runner_g_01_nmr_forward import session


_RUNNER = Path("/reviewed-root/models/g_01_nmr_forward/runner")
_PRIVATE = "private-prediction-or-diagnostic-marker"
_SPEC = spec_from_file_location("g01_composition_checker", _RUNNER / "serve_check.py")
_CHECKER = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CHECKER)


class G01RunnerCompositionTests(unittest.TestCase):
    def test_activation_failure_closes_the_constructed_owner(self) -> None:
        """Fail before readiness; the checker still awaits its original owner."""

        owner = SimpleNamespace(aclose=AsyncMock())
        failure = RuntimeError("scripted activation failure")
        activation = Mock(side_effect=failure)
        with patch.object(_CHECKER, "UnixRunnerBackend", return_value=owner), patch.object(
            _CHECKER, "AnalysisProcessor", activation,
        ):
            with self.assertRaises(RuntimeError) as caught:
                _CHECKER.main()
        self.assertIs(caught.exception, failure)
        activation.assert_called_once()
        self.assertIs(activation.call_args.kwargs["runner_backend"], owner)
        owner.aclose.assert_awaited_once()

    def test_declared_volume_exposes_the_worker_socket_at_the_binding_path(self) -> None:
        """Check literal wiring, not Compose merging or endpoint readiness."""

        for filename, mount in (
            ("serve.compose.yml", "- runner-session-g01:/run/magnet"),
            ("serve-check.compose.yml", "- runner-session-g01:/run/magnet/implementations/g01"),
        ):
            with self.subTest(filename=filename):
                lines = (_RUNNER / filename).read_text(encoding="utf-8").splitlines()
                self.assertIn(mount, {line.strip() for line in lines})

    def test_one_session_sends_admission_reuse_and_verbosity_inputs_and_closes(self) -> None:
        requests, output = self._run_main()
        baseline = [
            {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "CDCl3"},
            {"smiles": "CCO", "h_solvent": "DMSO-d6", "c_solvent": "DMSO-d6"},
            {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "CDCl3"},
        ]
        self.assertEqual([request["request_id"] for request in requests], list(range(1, 22)))
        self.assertEqual([request["model_input"] for request in requests], [
            *baseline, *baseline,
            {"smiles": "CCO", "h_solvent": "private-g01-runtime-rejection-marker-solvent", "c_solvent": "private-g01-runtime-rejection-marker-solvent"},
            baseline[-1],
            {"smiles": "private-g01-runtime-rejection-marker-smiles", "h_solvent": "CDCl3", "c_solvent": "CDCl3"},
            baseline[-1],
            {"smiles": "CCO", "h_solvent": "mixed", "c_solvent": "mixed"},
            baseline[-1],
            {"smiles": "C" * 161, "h_solvent": "CDCl3", "c_solvent": "CDCl3"},
            baseline[-1],
            {"smiles": "[2H]O[2H]", "h_solvent": "CDCl3", "c_solvent": "CDCl3"},
            baseline[-1],
            {"smiles": "N", "h_solvent": "DMSO-d6", "c_solvent": "DMSO-d6"},
            baseline[-1],
            *([baseline[-1]] * 3),
        ])
        self.assertIn("attachment/readiness elapsed", output)
        self.assertIn("rejection and reuse OK", output)

    def test_valid_correspondence_drift_fails_without_success_or_private_output(self) -> None:
        for request_id, field, replacement in (
            (3, "h_atom_indices", [2]),
            (3, "c_atom_indices", [2]),
            (3, "projected_atom_mapped_cxsmiles", _PRIVATE + "-changed"),
            (4, "h_atom_indices", [2]),
            (4, "projected_atom_mapped_cxsmiles", _PRIVATE + "-changed"),
            (5, "c_atom_indices", [2]),
            (5, "projected_atom_mapped_cxsmiles", _PRIVATE + "-changed"),
            (18, "h_atom_indices", [2]),
        ):
            with self.subTest(request_id=request_id, field=field), self.assertRaises(AssertionError) as caught:
                self._run_main(change_at=(request_id, field, replacement))
            self.assertIn("atom correspondence", str(caught.exception))
            self.assertNotIn(_PRIVATE, "".join(traceback.format_exception(caught.exception)))

    def test_execution_failure_is_not_success_or_loaded_rejection(self) -> None:
        for request_id in (1, 7):
            with self.subTest(request_id=request_id), self.assertRaises(AssertionError) as caught:
                self._run_main(fail_at=request_id)
            message = "".join(traceback.format_exception(caught.exception))
            self.assertIn(f"request {request_id}", message)
            self.assertNotIn(_PRIVATE, message)

    def test_cleanup_omission_is_not_hidden_by_fixture_cleanup(self) -> None:
        with patch.object(Runner, "aclose", return_value=None):
            with self.assertRaises(AssertionError) as caught:
                self._run_main()
        self.assertIn("checker did not close", str(caught.exception))

    def test_incomplete_wrong_limit_or_private_rejection_cannot_certify_the_native_reason(self) -> None:
        for request_id, diagnostic in (
            (7, "Cannot predict NMR properties."),
            (7, "h_solvent does not identify a supported single solvent: "
                "private-g01-runtime-rejection-marker"),
            (13, "ForwardInference: cannot predict: graph_atoms=485 exceeds "
                 "self.max_graph_atoms after hydrogen projection."),
            (13, "ForwardInference: cannot predict: graph_atoms=485 exceeds "
                 "self.max_graph_atoms=400 after hydrogen projection."),
            (13, "ForwardInference: cannot predict: graph_atoms=485 exceeds "
                 "self.max_graph_atoms=1600 after hydrogen projection."),
        ):
            with self.subTest(request_id=request_id), self.assertRaises(AssertionError) as caught:
                self._run_main(rejection_at=(request_id, diagnostic))
            message = "".join(traceback.format_exception(caught.exception))
            self.assertIn("terminal rejection", message)
            self.assertNotIn("private-g01-runtime-rejection-marker", message)

    def _run_main(self, *, change_at=None, fail_at=None, rejection_at=None):
        """Run real frames and retain independent foreground/peer failures."""

        client, server = socket.socketpair()
        client.settimeout(5)
        server.settimeout(5)
        requests = []
        peer_failures = []
        peer_closed = threading.Event()
        output = io.StringIO()

        def peer():
            try:
                with server:
                    while True:
                        try:
                            request = session.receive_document(server)
                        except RunnerSessionClosed:
                            peer_closed.set()
                            return
                        session.validate_predict_request(request)
                        requests.append(request)
                        response = _response(request, fail=request["request_id"] == fail_at)
                        if rejection_at is not None and request["request_id"] == rejection_at[0]:
                            response["diagnostic"] = rejection_at[1]
                        if change_at is not None and request["request_id"] == change_at[0]:
                            response["result"][change_at[1]] = change_at[2]
                        # Faults must reach checker-owned branches, not fail the
                        # shared wire validator before correspondence checking.
                        session.validate_predict_response(response, request)
                        session.send_document(server, response)
            except BaseException as error:
                peer_failures.append(error)

        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        failures = []
        try:
            with patch.object(_PROCESSOR, "open_ready_runner_session", return_value=client) as opened:
                with redirect_stdout(output):
                    _CHECKER.main()
                opened.assert_called_once()
        except BaseException as error:
            failures.append(error)
        finally:
            foreground_failed = bool(failures)
            if client.fileno() != -1:
                failures.append(AssertionError("G01 checker did not close its owner socket before returning."))
            abandon_runner_socket(client)
            thread.join(6)
            if thread.is_alive():
                try:
                    server.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                thread.join(1)
            abandon_runner_socket(server)
            if thread.is_alive():
                failures.append(AssertionError("G01 scripted peer did not stop after session closure."))
            failures.extend(peer_failures)
            if not peer_closed.is_set():
                failures.append(AssertionError("G01 checker did not signal owner closure to its scripted peer."))
        if failures:
            if foreground_failed:
                self.assertNotIn("rejection and reuse OK", output.getvalue())
            self.assertNotIn(_PRIVATE, output.getvalue())
            if len(failures) == 1:
                raise failures[0]
            raise BaseExceptionGroup("G01 checker and scripted peer failures", failures)
        self.assertEqual(client.fileno(), -1)
        return requests, output.getvalue()


def _response(request, *, fail):
    """Supply structurally valid fixtures without pretending to do inference."""

    request_id = request["request_id"]
    if fail or request_id in (7, 9, 11, 13, 15, 17):
        reasons = {
            7: "ForwardInference: cannot predict: h_solvent does not identify a supported single solvent.",
            9: "ForwardInference: cannot predict: the molecular input could not be projected or encoded for this model.",
            11: "ForwardInference: cannot predict: h_solvent does not identify a supported single solvent.",
            13: "ForwardInference: cannot predict: graph_atoms=485 exceeds self.max_graph_atoms=160 after hydrogen projection.",
            15: "ForwardInference: cannot predict hydrogen: after hydrogen projection there are no eligible 1H atoms.",
            17: "ForwardInference: cannot predict carbon: after hydrogen projection there are no carbon atoms.",
        }
        return {
            "schema_id": session.PREDICT_FAILED_SCHEMA_ID if fail else session.PREDICT_REJECTED_SCHEMA_ID,
            "request_id": request_id, "diagnostic": _PRIVATE if fail else reasons[request_id],
        }
    value = request["model_input"]
    h = value["h_solvent"] is not None
    c = value["c_solvent"] is not None
    return {
        "schema_id": session.PREDICT_RESPONSE_SCHEMA_ID,
        "request_id": request_id,
        "result": {
            "projected_atom_mapped_cxsmiles": _PRIVATE,
            "h_atom_indices": [1] if h else [],
            "h_shifts_ppm": ["1"] if h else [],
            "h_reported_j_candidates_hz": [["1"] * 8] if h else [],
            "h_reported_j_count_probabilities": [["0"] * 9] if h else [],
            "h_multiplicity": ["s"] if h else [],
            "c_atom_indices": [0] if c else [],
            "c_shifts_ppm": ["1"] if c else [],
        },
    }


class G01RunnerShellDiagnosticsTests(unittest.TestCase):
    def test_g01_failure_cleanup_never_publishes_participant_logs(self) -> None:
        """Exercise the actual cleanup guard, not the engine or model failure."""

        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        cleanup = source.split("    finish_provider_check() {", 1)[1].split("    trap finish_provider_check EXIT", 1)[0]
        start = cleanup.index("# A failed disclosure assertion must not publish the raw")
        match = re.search(r'^\s+if \[\[.*?^\s+fi$', cleanup[start:], re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        script = (
            'provider_product_selection="$PRODUCT"\nscenario="$SCENARIO"\n'
            'runner_services=(runner-g01)\nevidence_status=0\n'
            'run_provider_check_compose() { printf "log-command:%s\\n" "$*" >&2; printf "%s\\n" "$PRIVATE" >&2; }\n'
            + match.group()
        )
        for product, scenario, published in (
            ("g01_local", "nominal", False), ("g01_local", "g01-recovery", False),
            ("g01_local", "g01-terminal-replay", False), ("g01_local", "g01-start-replay", False),
            ("g01_local", "unlisted-proof", False), ("default", "nominal", True),
            ("proart", "nominal", False), ("proart", "unlisted-proof", False),
        ):
            with self.subTest(product=product, scenario=scenario):
                result = subprocess.run(["/bin/bash", "-c", script], env={
                    "PRODUCT": product, "SCENARIO": scenario, "PRIVATE": _PRIVATE,
                }, capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, (
                    "log-command:60s logs --no-color --tail 80 fixture provider runner-g01\n" + _PRIVATE + "\n"
                    if published else ""
                ))

    def test_terminal_replay_render_keeps_the_opt_in_journal_reader(self) -> None:
        """Check the actual render argv; native Compose owns profile projection."""

        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        match = re.search(r"^render_provider_proof_compose\(\) \{\n.*?^\}", source, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        script = 'repo_root=/reviewed-root\nrun_bounded() { shift; "$@"; }\n' + match.group() + '\nrender_provider_proof_compose "$SCENARIO" proof-project -f /proof.yml'
        topology = "services:\n  journal-check:\n    profiles: [journal-check]\n"
        with tempfile.TemporaryDirectory() as temporary:
            for scenario, profiled in (("nominal", False), ("g01-recovery", False),
                                       ("g01-start-replay", False), ("g01-terminal-replay", True)):
                with self.subTest(scenario=scenario):
                    log = Path(temporary) / scenario
                    result = subprocess.run(["/bin/bash", "-c", script], env={
                        "PATH": "/test-tools:/usr/bin:/bin", "SCENARIO": scenario,
                        "FAKE_DOCKER_LOG": str(log), "FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT": topology,
                    }, capture_output=True, text=True, check=False, timeout=5)
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, topology)
                    self.assertEqual(result.stderr, "")
                    command = log.read_text(encoding="utf-8").strip()
                    self.assertEqual("--profile journal-check" in command, profiled)
                    self.assertTrue(command.endswith(" config"))
                    self.assertIn("-p proof-project --project-directory /reviewed-root -f /proof.yml", command)

    def test_terminal_replay_prediction_count_gate_does_not_publish_logs(self) -> None:
        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        match = re.search(r"^verify_g01_prediction_count\(\) \{\n.*?^\}", source, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        script = 'fail() { printf "%s\\n" "$@" >&2; exit 2; }\n' + match.group() + '\nverify_g01_prediction_count "$COUNT" "$LOGS"'
        request = "event=request_received request_id=1"
        for expected, logs, accepted in (
            ("0", "event=worker_started", True), ("1", request, True),
            ("0", request + _PRIVATE, False), ("1", request + "\n" + request + _PRIVATE, False),
        ):
            with self.subTest(expected=expected, accepted=accepted):
                result = subprocess.run(["/bin/bash", "-c", script], env={"COUNT": expected, "LOGS": logs},
                                        capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0 if accepted else 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn(_PRIVATE, result.stderr)
                self.assertNotIn("event=request_received", result.stderr)
                if not accepted:
                    self.assertIn("prediction requests", result.stderr)

    def test_recovery_retirement_requires_matching_terminal_and_private_fault_evidence(self) -> None:
        """Execute only the reviewed pure gate, never the engine dispatcher."""

        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        match = re.search(r"^verify_g01_recovery_retirement\(\) \{\n.*?^\}", source, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        script = 'fail() { printf "%s\\n" "$@" >&2; exit 2; }\n' + match.group() + '\nverify_g01_recovery_retirement "$STATUS" "$LOGS"'
        native = (
            "event=native_prediction_returned\n"
            "phase=projection error_type=ServingExecutionError a predicted value is not a number (NaN) or is infinite\n"
        )
        worker_exit = "event=worker_exited returncode=70"
        owner_loss = "event=owner_session_lost worker_returncode=-15"
        for status, logs, accepted in (
            ("70", native + worker_exit, True), ("72", native + owner_loss, True),
            ("70", native + owner_loss, False), ("72", native + worker_exit, False),
            ("70", native, False), ("72", native, False),
            ("0", native + worker_exit, False), ("137", native + owner_loss, False),
            (_PRIVATE, native + worker_exit, False),
            ("70", "phase=projection\n" + worker_exit, False),
            ("72", "event=native_prediction_returned\n" + owner_loss, False),
            ("70", native + worker_exit + "\nprivate-g01-projection-fault", False),
            ("72", native + owner_loss + "\nprivate-g01-projection-fault", False),
            ("70", native.replace(" a predicted value is not a number (NaN) or is infinite", "") + worker_exit, False),
            ("72", native.replace("error_type=ServingExecutionError", "error_type=RuntimeError") + owner_loss, False),
            ("70", native.replace(" a predicted value is not a number (NaN) or is infinite", "\na predicted value is not a number (NaN) or is infinite") + worker_exit, False),
        ):
            with self.subTest(status=status, accepted=accepted):
                result = subprocess.run(["/bin/bash", "-c", script], env={"STATUS": status, "LOGS": logs},
                                        capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0 if accepted else 2)
                rendered = result.stdout + result.stderr
                self.assertNotIn(_PRIVATE, rendered)
                self.assertNotIn("private-g01-projection-fault", rendered)
                self.assertNotIn("phase=projection", rendered)
                if accepted:
                    self.assertIn(f"container_exit={status}", result.stdout)
                    self.assertEqual(result.stderr, "")
                else:
                    self.assertIn("Cannot complete G01 recovery proof", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_only_explicit_check_argument_selects_the_diagnostic_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            python = Path(temporary) / "python"
            # Scratch is noexec in the reviewed test container. The symlink
            # records fixed, space-free arguments using an existing executable.
            python.symlink_to("/usr/bin/echo")
            environment = {
                "PATH": temporary, "G01_DEVICE": "cpu",
                "G01_WORKER_TERMINATE_GRACE_SECONDS": "5",
                "G01_WORKER_KILL_WAIT_SECONDS": "5",
            }
            for arguments, worker in (
                ([], "serving_worker.py"),
                (["--checkpoint-check"], "checkpoint_check.py"),
                (["--projection-failure-check"], "projection_failure_check.py"),
            ):
                with self.subTest(worker=worker):
                    result = subprocess.run(
                        ["/bin/sh", str(_RUNNER / "serve.sh"), *arguments],
                        env=environment, capture_output=True, text=True,
                        check=False, timeout=5,
                    )
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout.split(), [
                        "-P", "/opt/g01/runner/owner_session_supervisor.py", "5", "5",
                        "--", "python", "-P", f"/opt/g01/runner/{worker}", "--device", "cpu",
                    ])
                    self.assertEqual(result.stderr, "")

    def test_unknown_or_extra_launcher_arguments_stop_before_execution(self) -> None:
        for arguments in ([_PRIVATE], ["--checkpoint-check", _PRIVATE],
                          ["--projection-failure-check", _PRIVATE], ["", ""]):
            with self.subTest(argument_count=len(arguments)):
                result = subprocess.run(
                    ["/bin/sh", str(_RUNNER / "serve.sh"), *arguments],
                    env={"G01_DEVICE": "cpu"}, capture_output=True, text=True,
                    check=False, timeout=5,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("no arguments", result.stderr)
                self.assertIn("--checkpoint-check", result.stderr)
                self.assertNotIn(_PRIVATE, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_device_and_each_budget_stop_before_python_execution(self) -> None:
        for environment, fact in (
            ({"G01_DEVICE": _PRIVATE}, "G01_DEVICE"),
            ({"G01_DEVICE": "cpu"}, "G01_WORKER_TERMINATE_GRACE_SECONDS"),
            ({"G01_DEVICE": "cpu", "G01_WORKER_TERMINATE_GRACE_SECONDS": "5"}, "G01_WORKER_KILL_WAIT_SECONDS"),
        ):
            with self.subTest(fact=fact):
                result = subprocess.run(
                    ["/bin/sh", str(_RUNNER / "serve.sh")], env=environment,
                    capture_output=True, text=True, check=False, timeout=5,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("Cannot start G01 runner", result.stderr)
                self.assertIn(fact, result.stderr)
                self.assertNotIn(_PRIVATE, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_missing_component_prevents_the_supplied_command(self) -> None:
        self.assertFalse(Path("/opt/g01").exists())
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "command-entered"
            result = subprocess.run(
                ["/bin/sh", str(_RUNNER / "runner-entrypoint.sh"), "/usr/bin/touch", str(marker)],
                env={"PATH": os.defpath}, capture_output=True, text=True, check=False, timeout=5,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("Cannot start G01 runner", result.stderr)
            self.assertIn("/opt/g01", result.stderr)
            self.assertIn("directory", result.stderr)
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
