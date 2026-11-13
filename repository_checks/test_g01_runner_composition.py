"""Prove G01 checker framing and control flow with scripted session frames.

Only SDK control is scripted. The common owner consumes real scientific READY
and response frames and retires the real scientific Runner. Actual descriptor
transfer, native reap, chemistry and checkpoint loading are not established here.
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

from provider_core.runner_session import Retirement

from magnet_provider.runner_session import RunnerSessionClosed, abandon_runner_socket
from magnet_provider import native_runner_boot_owner as native_owner
from provider_core.runner import LOCK_NAME
from magnet_provider_bindings.g_01_nmr_forward import processor as _PROCESSOR
from magnet_provider_bindings.g_01_nmr_forward.runner import Runner
from magnet_runner_contracts.runner_g_01_nmr_forward import session


_RUNNER = Path("/reviewed-root/models/g_01_nmr_forward/runner")
_PRIVATE = "private-prediction-or-diagnostic-marker"
_SPEC = spec_from_file_location("g01_composition_checker", _RUNNER / "serve_check.py")
_CHECKER = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CHECKER)


class _Lifecycle:
    """Script native confirmation; real supervision is qualified separately."""

    control_connected = True
    role = "g_01_nmr_forward"
    operation = "a" * 32
    retirement = None
    original_exit = None
    retirement_seconds = 30

    def __init__(self, connection):
        self.connection = self.science = connection
        self.control_connected = False
        self.retire_calls = self.close_calls = 0
        self.stop_requested = False

    def connect(self, *, deadline):
        self.control_connected = True

    def request_stop(self):
        self.stop_requested = True

    def mark_interruption(self):
        pass

    def observe_retirement(self, *, deadline):
        if not self.stop_requested:
            from provider_core.runner_protocol import LifecycleRejected
            raise LifecycleRejected("This authored fixture supplies no original native exit observation.")
        self.retire_calls += 1
        self.retirement = Retirement(returncode=0, scratch_released=True)
        return self.retirement

    def close(self):
        if self.retire_calls != 1:
            raise AssertionError("Native ownership was released without one confirmation")
        self.close_calls += 1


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

    def test_sdk_supervisor_uses_declared_lifetime_bounds_and_stable_lock(self):
        import runpy
        from magnet_provider import owner_session_supervisor as supervisor
        from magnet_provider import runner_lifecycle as lifecycle
        from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_REF, RUNNER_SOCKET_PATH
        with patch.object(supervisor, "main", return_value=None) as dispatch:
            with self.assertRaises(SystemExit) as exited:
                runpy.run_path(str(_RUNNER / "owner_session_supervisor.py"), run_name="__main__")
            self.assertIsNone(exited.exception.code)
            dispatch.assert_called_once_with(
                role=RUNNER_REF, socket_path=RUNNER_SOCKET_PATH,
                scratch_path="/tmp/g01-runner-scratch", status_path="/run/magnet/g01-runner-status",
            )
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            socket_path = str(parent / "runner.sock")
            scratch, status = parent / "scratch", parent / "status"
            with patch.object(supervisor.sys, "argv", ["supervisor.py", "--", "python", "worker.py", "--device", "cpu"]), \
                    patch.object(supervisor, "run_supervisor") as run:
                for _ in range(2):
                    supervisor.main(role=RUNNER_REF, socket_path=socket_path,
                                    scratch_path=str(scratch), status_path=str(status))
                    observed = (parent / LOCK_NAME).stat()
                    if run.call_count == 1:
                        identity = observed.st_dev, observed.st_ino
                    self.assertEqual((observed.st_dev, observed.st_ino), identity)
                arguments = run.call_args.args[0]
                self.assertIn("--owner-session-lifetime", arguments)
                self.assertNotIn("--operation-seconds", arguments)
                for option, value in (
                    ("startup", lifecycle.STARTUP_SECONDS), ("terminate", lifecycle.TERMINATE_SECONDS),
                    ("kill", lifecycle.KILL_SECONDS), ("cleanup", lifecycle.CLEANUP_SECONDS),
                ):
                    self.assertEqual(arguments[arguments.index("--" + option + "-seconds") + 1], str(value))
                self.assertEqual(arguments[-5:], ["--", "python", "worker.py", "--device", "cpu"])
        composition = (_RUNNER / "serve.compose.yml").read_text()
        self.assertIn("stop_grace_period: 30s", composition)
        self.assertNotIn("G01_WORKER_TERMINATE_GRACE_SECONDS", composition)
        self.assertNotIn("G01_WORKER_KILL_WAIT_SECONDS", composition)
        self.assertGreater(30, lifecycle.RETIREMENT_SECONDS)
        self.assertEqual(lifecycle.RETIREMENT_SECONDS,
                         lifecycle.TERMINATE_SECONDS + lifecycle.KILL_SECONDS + lifecycle.CLEANUP_SECONDS + 5)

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
            with self.subTest(request_id=request_id, field=field):
                with self.assertRaises(AssertionError) as caught:
                    self._run_main(change_at=(request_id, field, replacement))
                self.assertIn("atom correspondence", str(caught.exception))
                self.assertNotIn(_PRIVATE, "".join(traceback.format_exception(caught.exception)))

    def test_execution_failure_is_not_success_or_loaded_rejection(self) -> None:
        for request_id in (1, 7):
            with self.subTest(request_id=request_id):
                expected = _PROCESSOR.RunnerExecutionFailed if request_id == 1 else AssertionError
                with self.assertRaises(expected) as caught:
                    self._run_main(fail_at=request_id)
                message = "".join(traceback.format_exception(caught.exception))
                if request_id == 1:
                    self.assertIn("runner reported an execution failure", message)
                else:
                    self.assertIn("request 7", message)
                self.assertNotIn(_PRIVATE, message)

    def test_cleanup_omission_is_not_hidden_by_fixture_cleanup(self) -> None:
        with patch.object(_PROCESSOR.UnixRunnerBackend, "aclose", return_value=None):
            with self.assertRaises(ExceptionGroup) as caught:
                self._run_main()
        self.assertTrue(any(
            isinstance(error, AssertionError) and "checker did not close" in str(error)
            for error in caught.exception.exceptions
        ))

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
            with self.subTest(request_id=request_id):
                with self.assertRaises(AssertionError) as caught:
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
                    session.send_document(server, {"schema_id": session.READY_SCHEMA_ID})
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
        foreground_failed = False
        directory = tempfile.TemporaryDirectory(prefix="g01-checker-")
        (Path(directory.name) / LOCK_NAME).touch(mode=0o600)
        lifecycle = _Lifecycle(client)
        try:
            with patch.object(native_owner, "LifecycleSession", return_value=lifecycle) as opened, \
                    patch.object(_CHECKER, "RUNNER_SOCKET_NAME", "runner.sock"), \
                    patch.object(_CHECKER, "UnixRunnerBackend", side_effect=lambda **settings: _PROCESSOR.UnixRunnerBackend(
                        **(settings | {"socket_path": str(Path(directory.name) / "runner.sock")}),
                    )):
                with redirect_stdout(output):
                    try:
                        _CHECKER.main()
                    except BaseException:
                        foreground_failed = True
                        raise
        except BaseException as error:
            failures.append(error)
        finally:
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
            directory.cleanup()
        for check in (
            lambda: opened.assert_called_once(),
            lambda: self.assertEqual(lifecycle.retire_calls, 1),
            lambda: self.assertEqual(lifecycle.close_calls, 1),
        ):
            try:
                check()
            except AssertionError as error:
                failures.append(error)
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
            ("g01_local", "g01-start-replay", False),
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

    def test_prediction_count_gate_does_not_publish_logs(self) -> None:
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

    def test_recovery_retirement_requires_correlated_sdk_and_provider_evidence(self) -> None:
        """Run actual host selectors; no model or container executes here."""

        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        helpers = []
        for name in ("runner_child_operation", "g01_fault_child_operation", "runner_child_retirement_returncode", "verify_runner_provider_retirement"):
            match = re.search(r"^" + name + r"\(\) \{\n.*?^\}", source, re.MULTILINE | re.DOTALL)
            self.assertIsNotNone(match)
            helpers.append(match.group())
        script = (
            'fail() { printf "%s\\n" "$@" >&2; exit 2; }\n'
            + "\n".join(helpers)
            + '\nif [[ "$MODE" == fault ]]; then operation="$(g01_fault_child_operation "$LOGS")"; '
            'else operation="$(runner_child_operation "$LOGS")"; fi && '
            'verify_runner_provider_retirement "$ROLE" "$operation" "$LOGS" "$PROVIDER_LOGS" || '
            'fail "Cannot complete G01 provider proof: correlated retirement was not observed."'
        )
        operation, later = "a" * 32, "b" * 32
        start = f"INFO event=child_started operation={operation} pid=17\n"
        native = (
            "event=native_prediction_returned\n"
            "phase=projection error_type=ServingExecutionError a predicted value is not a number (NaN) or is infinite\n"
        )
        retired = f"INFO event=child_retired operation={operation} returncode=-15 reason=owner_lost\n"
        receipt = (
            "provider_event='runner_child_retirement_confirmed'; runner_role='g_01_nmr_forward'; "
            f"operation='{operation}'; returncode=-15; scratch_released=True"
        )
        complete = start + native + retired
        later_started = f"INFO event=child_started operation={later} pid=18\n"
        for mode, logs, provider_logs, accepted in (
            ("fault", complete, receipt, True),
            # Recovery selects the fault operation even when readiness opened an idle child.
            ("fault", complete + later_started, receipt, True),
            # Final teardown must not accept an older retired operation.
            ("latest", complete + later_started, receipt, False),
            ("latest", complete, receipt, True),
            ("fault", complete, receipt.replace(operation, later), False),
            ("latest", complete, receipt.replace("g_01_nmr_forward", "e_01_jvae_nmrexp"), False),
            ("fault", complete, receipt.replace("returncode=-15", "returncode=70"), False),
            ("fault", complete, receipt.replace("scratch_released=True", "scratch_released=False"), False),
            ("fault", complete, receipt.replace("; scratch_released=True", ""), False),
            ("fault", start + native, receipt, False),
            ("fault", native + retired, receipt, False),
            ("fault", start + native + "event=worker_exited returncode=70", receipt, False),
            ("fault", start + "phase=projection\n" + retired, receipt, False),
            ("fault", start + "event=native_prediction_returned\n" + retired, receipt, False),
            ("fault", complete.replace("error_type=ServingExecutionError", "error_type=RuntimeError"), receipt, False),
            ("fault", complete.replace(" a predicted value is not a number (NaN) or is infinite", "\na predicted value is not a number (NaN) or is infinite"), receipt, False),
            ("fault", complete + "private-g01-projection-fault", receipt, False),
            ("fault", complete, receipt + "\nprivate-g01-projection-fault", False),
            ("fault", start + native + "event=owner_session_lost " + _PRIVATE, receipt, False),
        ):
            with self.subTest(mode=mode, accepted=accepted):
                result = subprocess.run(["/bin/bash", "-c", script], env={
                    "MODE": mode, "ROLE": "g_01_nmr_forward", "LOGS": logs, "PROVIDER_LOGS": provider_logs,
                }, capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0 if accepted else 2)
                rendered = result.stdout + result.stderr
                self.assertNotIn(_PRIVATE, rendered)
                self.assertNotIn("private-g01-projection-fault", rendered)
                self.assertNotIn("phase=projection", rendered)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "" if accepted else (
                    "Cannot complete G01 provider proof: correlated retirement was not observed.\n"
                ))
        for role in ("e_01_jvae_nmrexp", "e_02_ch_nmrexp"):
            with self.subTest(role=role):
                result = subprocess.run(["/bin/bash", "-c", script], env={
                    "MODE": "latest", "ROLE": role, "LOGS": start + retired,
                    "PROVIDER_LOGS": receipt.replace("g_01_nmr_forward", role),
                }, capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout + result.stderr, "")

    def test_recovery_recreation_follows_retirement_and_keeps_job_held(self) -> None:
        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        start = source.index("        local first_runner=${runner_containers[0]}")
        end = source.index('\n    fi\n    if [[ "$provider_product_selection" == proart', start)
        actual = source[start:end]
        first, replacement = "a" * 64, "b" * 64
        script = r"""
fail() { printf '%s\n' "$@" >&2; exit 2; }
exit_external_failure() { exit "$1"; }
wait_runner_provider_retirement() {
    printf 'retirement:%s\n' "$*" >> "$TRACE"
    [[ "$FAIL_RETIREMENT" == 0 ]] || exit 2
}
run_bounded() {
    case "$*" in
        '5s docker logs --tail 80 fixture') printf 'event=failure_receipt_sent\n' ;;
        '30s docker inspect --format '*) printf 'sha256:fixture true ["/opt/g01/runner/serve.sh"]\n' ;;
        *) exit 9 ;;
    esac
}
run_provider_check_compose() {
    printf 'compose:%s\n' "$*" >> "$TRACE"
    case "$*" in
        '3m up -d --no-build --pull never --no-deps --force-recreate runner-g01') ;;
        '60s ps -q --no-trunc --all runner-g01') printf '%s\n' "$REPLACEMENT" ;;
        *) exit 9 ;;
    esac
}
rm() { printf 'release:%s\n' "$*" >> "$TRACE"; }
exercise_actual_recovery() {
    local runner_containers=("$FIRST") runner_images=([g01]=sha256:fixture)
    local provider_container=provider fixture_container=fixture status=0
    local runner_services=(runner-g01)
    local -A runner_roles_by_service=([runner-g01]=g_01_nmr_forward)
    local normal_composition_snapshot=normal composition_snapshot=fault replacement_hold=hold
""".replace('local runner_containers=("$FIRST") runner_images=([g01]=sha256:fixture)',
                   'local runner_containers=("$FIRST"); local -A runner_images=([g01]=sha256:fixture)')
        script += actual + '\n}\nexercise_actual_recovery\n'
        for fail_retirement in (False, True):
            with self.subTest(fail_retirement=fail_retirement), tempfile.TemporaryDirectory() as temporary:
                trace = Path(temporary) / "trace"
                result = subprocess.run(["/bin/bash", "-c", script], env={
                    "TRACE": str(trace), "FIRST": first, "REPLACEMENT": replacement,
                    "FAIL_RETIREMENT": str(int(fail_retirement)),
                }, capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 2 if fail_retirement else 0)
                expected = [f"retirement:{first} provider g_01_nmr_forward fault 300"]
                if not fail_retirement:
                    expected += [
                        "compose:3m up -d --no-build --pull never --no-deps --force-recreate runner-g01",
                        "compose:60s ps -q --no-trunc --all runner-g01",
                        "release:-- hold",
                    ]
                self.assertEqual(trace.read_text().splitlines(), expected)

    def test_final_cleanup_stops_all_sdk_supervisors_after_latest_retirement(self) -> None:
        source = Path("/reviewed-root/scripts/provider-deployment.sh").read_text(encoding="utf-8")
        start = source.index('    for index in "${!runner_containers[@]}"; do', source.index('    [[ "$provider_status" == 0 ]]'))
        end = source.index("    done\n", start) + len("    done\n")
        actual = source[start:end]
        script = r"""
fail() { printf '%s\n' "$@" >&2; exit 2; }
exit_external_failure() { exit "$1"; }
wait_runner_provider_retirement() {
    printf 'retirement:%s\n' "$*" >> "$TRACE"
    [[ "$FAIL_RETIREMENT" == 0 ]] || exit 2
}
run_provider_check_compose() { printf 'compose:%s\n' "$*" >> "$TRACE"; }
run_bounded() {
    printf 'wait:%s\n' "$*" >> "$TRACE"
    case "$*" in
        '45s docker wait g01'|'45s docker wait e01'|'45s docker wait e02') printf '0\n' ;;
        *) exit 9 ;;
    esac
}
exercise_actual_final_loop() {
    local runner_containers=(g01 e01 e02) runner_services=(runner-g01 runner-e01 runner-e02)
    local provider_container=provider status=0 runner_status index service
    local -A runner_roles_by_service=(
        [runner-g01]=g_01_nmr_forward [runner-e01]=e_01_jvae_nmrexp [runner-e02]=e_02_ch_nmrexp
    )
""" + actual + '\n}\nexercise_actual_final_loop\n'
        for fail_retirement in (False, True):
            with self.subTest(fail_retirement=fail_retirement), tempfile.TemporaryDirectory() as temporary:
                trace = Path(temporary) / "trace"
                result = subprocess.run(["/bin/bash", "-c", script], env={
                    "TRACE": str(trace), "FAIL_RETIREMENT": str(int(fail_retirement)),
                }, capture_output=True, text=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 2 if fail_retirement else 0)
                expected = ["retirement:g01 provider g_01_nmr_forward latest 45"]
                if not fail_retirement:
                    expected += [
                        "compose:45s stop runner-g01", "wait:45s docker wait g01",
                        "retirement:e01 provider e_01_jvae_nmrexp latest 45",
                        "compose:45s stop runner-e01", "wait:45s docker wait e01",
                        "retirement:e02 provider e_02_ch_nmrexp latest 45",
                        "compose:45s stop runner-e02", "wait:45s docker wait e02",
                    ]
                self.assertEqual(trace.read_text().splitlines(), expected)

    def test_only_explicit_check_argument_selects_the_diagnostic_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            python = Path(temporary) / "python"
            # Scratch is noexec in the reviewed test container. The symlink
            # records fixed, space-free arguments using an existing executable.
            python.symlink_to("/usr/bin/echo")
            environment = {
                "PATH": temporary, "G01_DEVICE": "cpu",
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
                        "-P", "/opt/g01/runner/owner_session_supervisor.py",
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

    def test_missing_or_invalid_device_stops_before_python_execution(self) -> None:
        for environment, fact in (
            ({"G01_DEVICE": _PRIVATE}, "G01_DEVICE"),
            ({}, "G01_DEVICE"),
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
