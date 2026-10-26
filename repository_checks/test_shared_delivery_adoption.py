"""Prove the real replacement seam refuses unsafe legacy adoption without Docker."""

from pathlib import Path
import os
import shlex
import subprocess
import tempfile
import unittest


_SOURCE = Path("/reviewed-root/scripts/provider-deployment.sh").read_text()


def _function(name):
    start = _SOURCE.index(name + "() {")
    return _SOURCE[start:_SOURCE.index("\n}\n", start) + 3]


class SharedDeliveryAdoptionTests(unittest.TestCase):
    def run_replacement(self, scenario):
        start = _SOURCE.index("    stop_provider_and_require_stable_stop \\", _SOURCE.index("run_deployment_up()"))
        end = _SOURCE.index("    require_running_service_image", start)
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "trace"
            script = r'''
set -euo pipefail
deployment=fixture
project=magnet-deploy-provider-fixture
provider_image_id=sha256:1111111111111111111111111111111111111111111111111111111111111111
bundle_directory=/private/frozen
composition_snapshot=/private/frozen/compose.yml
provider_startup_wait_seconds=120
provider_validation_operation=provider-startup-validation
repo_root=/reviewed-root
declare -A runner_images=()
trace() { printf '%q ' "$@" >> "$TRACE"; printf '\n' >> "$TRACE"; }
fail() { printf '%s\n' "$@" >&2; exit 2; }
exit_external_failure() { local status=$1; shift; printf '%s\n' "$@" >&2; exit "$status"; }
run_bounded() { shift; "$@"; }
read_toml_string() {
    if [[ $3 == server_a ]]; then printf -v "$1" '%s' https://api.example.test;
    else printf -v "$1" '%s' provider:fixture; fi
}
docker() {
    case "$1 $2" in
        'volume ls') [[ $SCENARIO == absent ]] || printf '%s\n' "${project}_terminal-outbox" ;;
        'ps -q') [[ $SCENARIO != users ]] || printf '%s\n' running-owner ;;
        'run --pull') trace reader "$@"; [[ $SCENARIO != refused ]] || return 2 ;;
        'ps -aq') trace retirement; [[ $SCENARIO != remaining ]] || printf '%s\n' reader-id ;;
        *) trace unexpected_engine "$@"; printf 'Unexpected engine call\n' >&2; return 99 ;;
    esac
    return 0
}
stop_provider_and_require_stable_stop() { trace stop; }
reconcile_selected_runners() { trace runners; }
run_captured_deployment_compose() { trace provider; }
'''
            script += _function("require_legacy_terminal_adoption") + "\n" + _SOURCE[start:end]
            result = subprocess.run(
                ["/bin/bash", "-c", script], capture_output=True,
                env={**os.environ, "TRACE": str(trace), "SCENARIO": scenario},
                timeout=5,
            )
            events = [shlex.split(line) for line in trace.read_text().splitlines()]
        return result, events

    def test_missing_legacy_volume_proceeds_without_reader(self):
        result, events = self.run_replacement("absent")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual([event[0] for event in events], ["stop", "runners", "provider"])

    def test_adoption_is_read_only_and_retires_before_runner_or_provider_start(self):
        result, events = self.run_replacement("empty")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual([event[0] for event in events], ["stop", "reader", "retirement", "runners", "provider"])
        arguments = events[1][1:]
        self.assertIn("sha256:" + "1" * 64, arguments)
        self.assertEqual(arguments[arguments.index("--network") + 1], "none")
        self.assertIn("--read-only", arguments)
        self.assertIn("type=volume,src=magnet-deploy-provider-fixture_terminal-outbox,dst=/run/legacy-terminal,readonly", arguments)
        self.assertEqual(arguments[arguments.index("--user") + 1], "65532:65532")
        self.assertFalse(any("credential" in argument or "type=bind" in argument for argument in arguments))

    def test_refusal_live_user_or_unconfirmed_retirement_stops_replacement(self):
        for scenario in ("refused", "users", "remaining"):
            with self.subTest(scenario=scenario):
                result, events = self.run_replacement(scenario)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events[0], ["stop"])
                self.assertFalse({"runners", "provider"} & {event[0] for event in events})
                self.assertFalse(any(event[0] == "unexpected_engine" for event in events))
