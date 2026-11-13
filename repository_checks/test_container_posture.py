"""Prove reviewed container authority and host-side composition declarations."""

from __future__ import annotations

import os
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tomllib
import unittest


REVIEWED_ROOT = Path("/reviewed-root")


class RuntimePostureTests(unittest.TestCase):
    def test_installer_matches_the_image_owned_sdk_record(self) -> None:
        record = json.loads(Path('/opt/provider-tools/installer/release.json').read_text())
        self.assertEqual(record['name'].split('-')[1], importlib.metadata.version('pip'))

    def test_runs_as_fixed_non_root_identity(self) -> None:
        self.assertEqual(os.getuid(), 65532)
        self.assertEqual(os.getgid(), 65532)

    def test_root_is_read_only_and_tmp_is_writable(self) -> None:
        root_mount = _mount_for("/")
        self.assertIn("ro", root_mount.mount_options)

        probe = Path("/tmp/repository-posture-write-probe")
        probe.write_text("expected", encoding="ascii")
        self.assertEqual(probe.read_text(encoding="ascii"), "expected")
        probe.unlink()

    def test_has_no_effective_linux_capabilities(self) -> None:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        capability_line = next(
            line for line in status.splitlines() if line.startswith("CapEff:")
        )
        self.assertEqual(int(capability_line.split()[1], 16), 0)

    def test_kernel_enforces_no_new_privileges(self) -> None:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        no_new_privs = next(
            line for line in status.splitlines() if line.startswith("NoNewPrivs:")
        )
        self.assertEqual(no_new_privs.split()[1], "1")

    def test_has_only_loopback_network_interface(self) -> None:
        interfaces = {path.name for path in Path("/sys/class/net").iterdir()}
        self.assertEqual(interfaces, {"lo"})

    def test_tmp_is_a_hardened_writable_tmpfs(self) -> None:
        tmp_mount = _mount_for("/tmp")
        self.assertEqual(tmp_mount.fs_type, "tmpfs")
        self.assertIn("rw", tmp_mount.mount_options)
        self.assertTrue({"noexec", "nosuid", "nodev"} <= tmp_mount.all_options)

    def test_cgroup_v2_enforces_resource_bounds(self) -> None:
        cgroup = Path("/sys/fs/cgroup")
        self.assertEqual((cgroup / "pids.max").read_text().strip(), "64")
        self.assertEqual((cgroup / "memory.max").read_text().strip(), "536870912")
        self.assertEqual((cgroup / "memory.swap.max").read_text().strip(), "0")
        self.assertEqual((cgroup / "cpu.max").read_text().strip(), "50000 100000")

    def test_fixture_install_retains_no_build_source(self) -> None:
        build_root = Path("/build")
        self.assertFalse((build_root / "models/embedded_fixture").exists())
        self.assertFalse((build_root / "test-products").exists())
        self.assertFalse(Path("/fixture-stage").exists())
        if build_root.exists():
            self.assertFalse(
                any(path.is_file() for path in build_root.rglob("*"))
            )


class ReviewedSourcePostureTests(unittest.TestCase):
    def test_api_retirement_with_only_shared_client_volumes(self) -> None:
        script = (REVIEWED_ROOT / "scripts/provider-deployment.sh").read_text()
        start = script.index("retire_superseded_api_volumes() {")
        end = script.index("\n}\n\nrender_selected_compose_files()", start) + 2
        function = script[start:end]
        old_services = {}
        for name, role in (("api", "proxy"), ("api-init", "initializer")):
            old_services[name] = {
                "labels": {"org.nmr-provider-tools.route": "test-project",
                           "org.nmr-provider-tools.route-role": role,
                           "org.nmr-provider-tools.binding": "selected",
                           "io.magnet.deployment": "fixture"},
                "volumes": [{"type": "volume", "source": "route", "target": "/route"}],
            }
        old = json.dumps({"services": old_services, "volumes": {
            "route": {"name": "old-route", "labels": {"io.magnet.deployment": "fixture"}},
        }})
        current = json.dumps({"services": {"provider": {}}, "volumes": {
            "api": {"name": "shared-api-example", "external": True},
            "outbox": {"name": "shared-outbox-example", "external": True},
            "lifetime": {"name": "provider-lifetime"},
            "runner": {"name": "runner-session"},
        }})
        shell = r'''
run_captured_deployment_compose() {
    if [[ "$3" == "$OLD_PLAN_PATH" ]]; then printf '%s' "$OLD_PLAN"; else printf '%s' "$CURRENT_PLAN"; fi
}
compose_inventory_contains() { [[ $'\n'"$1"$'\n' == *$'\n'"$2"$'\n'* ]]; }
fail() { printf '%s\n' "$@" >&2; exit 2; }
exit_external_failure() { local status=$1; shift; printf '%s\n' "$@" >&2; exit "$status"; }
python3() {
    [[ "${PARSER_STATUS:-0}" == 0 ]] || return "$PARSER_STATUS"
    command python3 "$@"
}
run_bounded() {
    shift
    case "$*" in
        "docker volume ls "*)
            [[ -f "$REMOVALS" ]] || printf '%s\n' old-route
            printf '%s\n' shared-api-example shared-outbox-example provider-lifetime runner-session ;;
        "docker volume inspect "*)
            printf '%s\n' "${!#}" >> "$INSPECTIONS"
            printf 'test-project\troute\tfixture\tlocal\t{}\tcreated\n' ;;
        "docker ps "*) : ;;
        "docker volume rm "*) printf '%s\n' "${!#}" >> "$REMOVALS" ;;
        *) return 97 ;;
    esac
}
api_volume_removal_attempted=0
''' + function + r'''
retire_superseded_api_volumes fixture test-project "$ROOT" "$ROOT/bundles/generation-current" current
'''
        with tempfile.TemporaryDirectory() as root:
            old_path = Path(root) / "bundles/generation-old/compose.yml"
            old_path.parent.mkdir(parents=True)
            old_path.write_text("fixture", encoding="ascii")
            removals = Path(root) / "removals"
            inspections = Path(root) / "inspections"
            environment = os.environ | {
                "ROOT": root, "OLD_PLAN_PATH": str(old_path), "OLD_PLAN": old,
                "CURRENT_PLAN": current, "REMOVALS": str(removals),
                "INSPECTIONS": str(inspections),
            }
            result = subprocess.run(["bash", "-c", shell], env=environment,
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(removals.read_text(encoding="ascii"), "old-route\n")
            self.assertEqual(set(inspections.read_text(encoding="ascii").splitlines()), {"old-route"})
            removals.unlink()
            for interruption in (130, 143):
                result = subprocess.run(["bash", "-c", shell],
                                        env=environment | {"PARSER_STATUS": str(interruption)},
                                        text=True, capture_output=True, check=False)
                self.assertEqual(result.returncode, interruption, result.stderr)
                self.assertFalse(removals.exists())
                self.assertTrue(old_path.exists())

    def test_frozen_volume_checks_declared_driver_options(self) -> None:
        script = (REVIEWED_ROOT / "scripts/provider-deployment.sh").read_text()
        start = script.index("require_frozen_volume_ownership() {")
        end = script.index("\n}\n\nadmit_temporary_volume_borrowers()", start) + 2
        function = script[start:end]
        composition = json.dumps({"volumes": {"runner-session-e01": {
            "name": "test_runner-session-e01", "driver": "local",
            "driver_opts": {"type": "tmpfs", "device": "tmpfs",
                            "o": "size=1m,uid=65532,gid=65532,mode=0700"},
        }}})
        shell = r'''
run_captured_deployment_compose() { printf '%s' "$COMPOSITION"; }
compose_inventory_contains() { [[ "$1" == "$2" ]]; }
python3() {
    if [[ "${COMPARATOR_STATUS:-0}" != 0 && "${4:-}" == *'actual, expected = json.loads'* ]]; then
        return "$COMPARATOR_STATUS"
    fi
    command python3 "$@"
}
run_bounded() {
    if [[ "$*" == *"volume ls"* ]]; then
        [[ "${OBSERVED_PRESENT:-1}" != 1 ]] || printf '%s\n' test_runner-session-e01
    elif [[ "$*" == *'.Driver'* ]]; then
        printf 'test\trunner-session-e01\tfixture\t%s\t%s\tcreated\n' "$OBSERVED_DRIVER" "$OBSERVED_OPTIONS"
    else
        printf 'test\trunner-session-e01\tfixture\n'
    fi
}
fail() { printf '%s\n' "$1" >&2; exit 2; }
exit_external_failure() { exit "$1"; }
''' + function + '\nrequire_frozen_volume_ownership fixture test ignored "No provider was stopped."\n'
        for size, driver, expected in (("1m", "local", 0), ("2m", "local", 2), ("1m", "other", 2)):
            options = json.dumps({"type": "tmpfs", "device": "tmpfs",
                                  "o": f"size={size},uid=65532,gid=65532,mode=0700"})
            result = subprocess.run(
                ["bash", "-c", shell],
                env=os.environ | {"COMPOSITION": composition, "OBSERVED_OPTIONS": options,
                                  "OBSERVED_DRIVER": driver},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, expected, result.stderr)
            if expected:
                self.assertIn("test_runner-session-e01", result.stderr)
                self.assertIn("driver or options", result.stderr)
                self.assertNotIn("uid=65532", result.stderr)
        empty_composition = json.dumps({"volumes": {"runner-session-e01": {
            "name": "test_runner-session-e01",
        }}})
        for present, options in (("1", "null"), ("0", "not-json")):
            result = subprocess.run(
                ["bash", "-c", shell],
                env=os.environ | {"COMPOSITION": empty_composition,
                                  "OBSERVED_PRESENT": present,
                                  "OBSERVED_OPTIONS": options,
                                  "OBSERVED_DRIVER": "local"},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        for interruption in (130, 143):
            result = subprocess.run(
                ["bash", "-c", shell],
                env=os.environ | {"COMPOSITION": composition, "OBSERVED_DRIVER": "local",
                                  "OBSERVED_OPTIONS": "{}", "COMPARATOR_STATUS": str(interruption)},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, interruption, result.stderr)

    def test_temporary_volume_repair_is_selected_without_mutation(self) -> None:
        script = (REVIEWED_ROOT / "scripts/provider-deployment.sh").read_text()
        start = script.index("require_frozen_volume_ownership() {")
        end = script.index("\n}\n\nadmit_temporary_volume_borrowers()", start) + 2
        function = script[start:end]
        composition = json.dumps({"volumes": {"runner-session-e01": {
            "name": "test_runner-session-e01", "driver": "local",
            "driver_opts": {"type": "tmpfs", "device": "tmpfs", "o": "size=1m"},
        }}})
        shell = r'''
run_captured_deployment_compose() { printf '%s' "$COMPOSITION"; }
compose_inventory_contains() { [[ "$1" == "$2" ]]; }
product_declares_runner_volume() { [[ "$1" == runner-session-e01 ]]; }
run_bounded() {
    if [[ "$*" == *"volume ls"* ]]; then
        printf '%s\n' test_runner-session-e01
    else
        printf 'test\trunner-session-e01\tfixture\tlocal\t%s\tcreated\n' "$OBSERVED_OPTIONS"
    fi
}
fail() { printf '%s\n' "$1" >&2; exit 2; }
exit_external_failure() { exit "$1"; }
declare -a repair_volume_names=() repair_volume_receipts=()
''' + function + '''
require_frozen_volume_ownership fixture test ignored "No provider was stopped." repair-temporary
printf '%s\n' "${repair_volume_names[@]}"
'''
        for options, expected in (({"type": "tmpfs", "device": "tmpfs", "o": "size=2m"}, 0),
                                  ({"type": "none", "device": "/data", "o": "bind"}, 2)):
            result = subprocess.run(
                ["bash", "-c", shell], env=os.environ | {
                    "COMPOSITION": composition, "OBSERVED_OPTIONS": json.dumps(options),
                }, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, expected, result.stderr)
            if expected == 0:
                self.assertEqual(result.stdout, "test_runner-session-e01\n")

    def test_temporary_volume_repair_drains_exact_borrowers_before_removal(self) -> None:
        script = (REVIEWED_ROOT / "scripts/provider-deployment.sh").read_text()
        start = script.index("admit_temporary_volume_borrowers() {")
        end = script.index("\n}\n\napi_route_service()", start) + 2
        functions = script[start:end]
        shell = r'''
repo_root=/fixture
provider=$(printf '%064d' 1)
runner=$(printf '%064d' 2)
volume=test_runner-session-e01
expected=$'test\trunner-session-e01\tfixture\tlocal\t{"device":"tmpfs","type":"tmpfs","o":"size=2m"}\tcreated'
declare -a repair_volume_names=("$volume") repair_volume_logicals=(runner-session-e01) repair_volume_receipts=("$expected") repair_borrower_ids=()
declare -A repair_borrower_services=()
run_bounded() {
    local args="$*" last=${!#} service
    if [[ "$args" == *'docker ps -a --no-trunc'* ]]; then
        printf '%s\ttest\tprovider\t/fixture\tfixture\tFalse\trunning\n' "$provider"
        if [[ "$SCENARIO" == foreign ]]; then service=other; else service=runner-e01; fi
        printf '%s\ttest\t%s\t/fixture\tfixture\tFalse\trunning\n' "$runner" "$service"
    elif [[ "$args" == *'docker ps -aq --no-trunc'* ]]; then
        [[ "$SCENARIO" != census_interrupt ]] || return 130
        [[ "$SCENARIO" != attachment ]] || printf '%s\n' "$runner"
    elif [[ "$args" == *'docker inspect --format'* && "$args" == *'.Config.Labels'* ]]; then
        if [[ "$last" == "$provider" ]]; then service=provider; else service=runner-e01; fi
        if [[ "$service" == provider ]]; then state=exited; else state=running; fi
        if [[ "$service" == provider && "$SCENARIO" == provider_failed ]]; then
            printf 'test\t%s\t/fixture\tfixture\tFalse\t%s\t137\ttrue\n' "$service" "$state"
        else
            printf 'test\t%s\t/fixture\tfixture\tFalse\t%s\t0\tfalse\n' "$service" "$state"
        fi
    elif [[ "$args" == *'docker inspect --format'* ]]; then
        printf 'exited\t0\tfalse\n'
    elif [[ "$args" == *'docker stop --time -1'* ]]; then
        printf 'runner-stop\n' >> "$TRACE"
        [[ "$SCENARIO" != stop_failed ]] || return 7
    elif [[ "$args" == *'docker rm '* ]]; then
        printf 'remove-container\n' >> "$TRACE"
    elif [[ "$args" == *'docker volume inspect'* ]]; then
        [[ "$SCENARIO" != inspect_interrupt ]] || return 143
        if [[ "$SCENARIO" == changed ]]; then printf 'changed\n'; else printf '%s\n' "$expected"; fi
    elif [[ "$args" == *'docker volume rm '* ]]; then
        printf 'remove-volume\n' >> "$TRACE"
        [[ "$SCENARIO" != removal_interrupt ]] || return 130
    elif [[ "$args" == *'docker volume ls'* ]]; then
        [[ "$SCENARIO" != list_interrupt ]] || return 143
    else
        printf 'unexpected command\n' >&2
        return 9
    fi
}
compose_inventory_contains() { [[ "$1" == "$2" ]]; }
fail() { printf '%s\n' "$@" >&2; exit 2; }
exit_external_failure() { local status=$1; shift; printf '%s\n' "$@" >&2; exit "$status"; }
''' + functions + '''
admit_temporary_volume_borrowers fixture test
printf 'provider-drained\n' >> "$TRACE"
repair_temporary_volumes fixture test
'''
        for scenario, expected_status in (
            ("success", 0), ("foreign", 2), ("provider_failed", 2), ("stop_failed", 7),
            ("attachment", 2), ("changed", 2), ("census_interrupt", 130),
            ("inspect_interrupt", 143), ("removal_interrupt", 130), ("list_interrupt", 143),
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                trace = Path(directory) / "trace"
                result = subprocess.run(
                    ["bash", "-c", shell],
                    env=os.environ | {"SCENARIO": scenario, "TRACE": str(trace)},
                    text=True, capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)
                events = trace.read_text().splitlines() if trace.exists() else []
                if scenario == "success":
                    self.assertEqual(events, ["provider-drained", "runner-stop", "remove-container", "remove-container", "remove-volume"])
                elif scenario == "foreign":
                    self.assertEqual(events, [])
                elif scenario not in ("removal_interrupt", "list_interrupt"):
                    self.assertNotIn("remove-volume", events)

    def test_deployment_failure_reports_prior_temporary_volume_removal(self) -> None:
        script = (REVIEWED_ROOT / "scripts/provider-deployment.sh").read_text()
        start = script.index("    cleanup_deployment_up() {")
        end = script.index("\n\n    trap cleanup_deployment_up EXIT", start)
        cleanup = script[start:end]
        shell = '''
deployment=fixture
validation_started=0
bundle_stage=''
bundle_directory=''
bundle_may_be_referenced=0
repair_volume_removal_attempted=$ATTEMPTED
repair_container_removal_attempted=$ATTEMPTED
''' + cleanup + '''
trap cleanup_deployment_up EXIT
printf 'route startup failed\\n' >&2
exit 7
'''
        for attempted in ("0", "1"):
            result = subprocess.run(
                ["bash", "-c", shell], env=os.environ | {"ATTEMPTED": attempted},
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 7)
            self.assertIn("route startup failed", result.stderr)
            if attempted == "1":
                self.assertIn("one or more volumes may have been removed", result.stderr)
                self.assertIn("provider startup may be incomplete", result.stderr)
                self.assertIn("containers may already have been removed", result.stderr)
            else:
                self.assertNotIn("volume removal was requested", result.stderr)

    def test_implementation_manifest_has_two_closed_shapes(self) -> None:
        parser = REVIEWED_ROOT / "scripts/provider-implementation-manifest.py"
        cases = (
            ('implementation_ref = "embedded"\n', 0),
            (
                'implementation_ref = "e01"\n'
                'runner_ref = "e_01_jvae_nmrexp"\n',
                0,
            ),
            ('runner_ref = "runner"\n', 2),
            ('implementation_ref = ""\n', 2),
            ('implementation_ref = "embedded"\nrunner_ref = ""\n', 2),
            ('implementation_ref = "embedded"\nextra = "fact"\n', 2),
            ('implementation_ref = ["embedded"]\n', 2),
            ('implementation_ref = "embedded"\n[runner_ref]\n', 2),
            ('implementation_ref = """e01\nrunner_ref=forged"""\n', 2),
            ('implementation_ref = "bad-ref"\n', 2),
            ('implementation_ref = "' + "a" * 129 + '"\n', 2),
            ('implementation_ref = "embedded"\nrunner_ref = "bad-ref"\n', 2),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            manifest = Path(temporary_directory) / "deployment.toml"
            for document, expected_status in cases:
                with self.subTest(document=document):
                    manifest.write_text(document, encoding="ascii")
                    result = subprocess.run(
                        [
                            "python3",
                            "-B",
                            "-P",
                            str(parser),
                            str(manifest),
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(
                        result.returncode, expected_status, result.stderr
                    )

    def test_runner_lifecycle_uses_runner_backed_traversal(
        self,
    ) -> None:
        source = (
            REVIEWED_ROOT / "scripts/provider-deployment.sh"
        ).read_text(encoding="utf-8")
        runner_callbacks = (
            "require_runner_compose_topology",
            "append_frozen_implementation_runner",
            "append_implementation_runner",
            "append_implementation_runner_service",
            "verify_implementation_runner_image",
            "retain_runner_selection",
            "resolve_implementation_runner_image",
            "retain_status_runner",
            "append_runner_implementation_choice",
        )
        for callback in runner_callbacks:
            with self.subTest(callback=callback):
                self.assertIn(
                    f"visit_runner_backed_implementations {callback}", source
                )
                self.assertNotIn(
                    f"visit_provider_implementations {callback}", source
                )

    def test_fake_docker_rejects_unmodeled_invocations(self) -> None:
        helper = Path("/test-tools/docker")
        for arguments in (
            ("unexpected-command", "private-sentinel"),
            ("compose", "frobnicate", "private-sentinel"),
        ):
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    [str(helper), *arguments],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 97)
                self.assertIn(
                    "unexpected fake docker invocation:",
                    result.stderr,
                )
                self.assertIn("private-sentinel", result.stderr)

    def test_local_image_reference_has_one_canonical_mapping_per_role(self) -> None:
        helper = REVIEWED_ROOT / "scripts/local-image-reference.sh"
        digest = "a" * 64
        provider = subprocess.run(
            [str(helper), "provider", f"sha256:{digest}"],
            check=False,
            capture_output=True,
            text=True,
        )
        runner = subprocess.run(
            [
                str(helper),
                "runner",
                f"sha256:{digest}",
                "e_01_jvae_nmrexp",
                "cuda13-x86_64",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        invalid_runner = subprocess.run(
            [str(helper), "runner", f"sha256:{digest}", "bad/name", "cpu"],
            check=False,
            capture_output=True,
            text=True,
        )
        invalid_digest = subprocess.run(
            [str(helper), "provider", digest],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(provider.returncode, 0, provider.stderr)
        self.assertEqual(
            provider.stdout, f"magnet-deploy/provider:inputs-{digest}\n"
        )
        self.assertEqual(runner.returncode, 0, runner.stderr)
        self.assertEqual(
            runner.stdout,
            "magnet-deploy/runner/e_01_jvae_nmrexp/cuda13-x86_64:"
            f"inputs-{digest}\n",
        )
        self.assertEqual(invalid_runner.returncode, 2)
        self.assertEqual(invalid_runner.stdout, "")
        self.assertEqual(invalid_digest.returncode, 2)
        self.assertEqual(invalid_digest.stdout, "")

    def test_image_identity_resolver_returns_one_exact_local_identity(self) -> None:
        resolver = REVIEWED_ROOT / "scripts/resolve-image-identity.sh"
        image_id = f"sha256:{'1' * 64}"
        input_id = f"sha256:{'3' * 64}"
        revision = "2" * 40
        environment = os.environ.copy() | {
            "PATH": f"/test-tools:{os.environ['PATH']}",
            "FAKE_DOCKER_IMAGE_ID": image_id,
            "FAKE_DOCKER_IMAGE_INPUT_ID": input_id,
            "FAKE_DOCKER_IMAGE_REVISION": revision,
        }

        result = subprocess.run(
            [str(resolver), "provider", "magnet-deploy/provider:inputs-test", input_id],
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{image_id}\n")
        self.assertEqual(result.stderr, "")

    def test_image_identity_resolver_explains_unselectable_images(self) -> None:
        resolver = REVIEWED_ROOT / "scripts/resolve-image-identity.sh"
        reference = "magnet-deploy/provider:inputs-test"
        input_id = f"sha256:{'3' * 64}"
        base_environment = os.environ.copy() | {
            "PATH": f"/test-tools:{os.environ['PATH']}",
            "FAKE_DOCKER_IMAGE_ID": f"sha256:{'1' * 64}",
            "FAKE_DOCKER_IMAGE_INPUT_ID": input_id,
            "FAKE_DOCKER_IMAGE_REVISION": "2" * 40,
        }
        cases = (
            (
                {"FAKE_DOCKER_IMAGE_INSPECT_STATUS": "1"},
                ("Cannot select the provider image", reference, "not available locally"),
            ),
            (
                {"FAKE_DOCKER_IMAGE_ID": "not-an-image-id"},
                ("Cannot select the provider image", "malformed image identity"),
            ),
            (
                {"FAKE_DOCKER_IMAGE_INPUT_ID": ""},
                ("Cannot select the provider image", "image-input label is missing or malformed"),
            ),
            (
                {"FAKE_DOCKER_IMAGE_INPUT_ID": f"sha256:{'4' * 64}"},
                (
                    "Cannot select the provider image",
                    f"requires inputs {input_id}",
                    f"records sha256:{'4' * 64}",
                ),
            ),
            (
                {"FAKE_DOCKER_IMAGE_REVISION": ""},
                ("Cannot select the provider image", "source-revision label is missing or malformed"),
            ),
        )
        for additions, diagnostics in cases:
            with self.subTest(diagnostics=diagnostics):
                result = subprocess.run(
                    [str(resolver), "provider", reference, input_id],
                    env=base_environment | additions,
                    check=False,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    # This case owns the no-terminal premise it asserts; the
                    # surrounding test runner may legitimately be interactive.
                    start_new_session=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 2)
                for diagnostic in diagnostics:
                    self.assertIn(diagnostic, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_image_identity_resolver_preserves_bounded_interruption(self) -> None:
        resolver = REVIEWED_ROOT / "scripts/resolve-image-identity.sh"
        input_id = f"sha256:{'3' * 64}"
        environment = os.environ.copy() | {
            "PATH": f"/test-tools:{os.environ['PATH']}",
        }
        reference = "provider:test"
        for status, diagnostics in (
            (124, ("inspection timed out", reference)),
            (137, ("exceeded its deadline", "was killed", reference)),
            (130, ()),
            (143, ()),
        ):
            with self.subTest(status=status):
                result = subprocess.run(
                    [str(resolver), "provider", reference, input_id],
                    env=environment
                    | {"FAKE_DOCKER_IMAGE_INSPECT_STATUS": str(status)},
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, status)
                self.assertEqual(result.stdout, "")
                if diagnostics:
                    for diagnostic in diagnostics:
                        self.assertIn(diagnostic, result.stderr)
                else:
                    self.assertEqual(result.stderr, "")

    def test_runner_image_selection_requires_its_target_label(self) -> None:
        resolver = REVIEWED_ROOT / "scripts/resolve-image-identity.sh"
        reference = "magnet-deploy/runner:inputs-test-cpu-x86_64"
        input_id = f"sha256:{'3' * 64}"
        environment = os.environ.copy() | {
            "PATH": f"/test-tools:{os.environ['PATH']}",
            "FAKE_DOCKER_IMAGE_ID": f"sha256:{'1' * 64}",
            "FAKE_DOCKER_IMAGE_INPUT_ID": input_id,
            "FAKE_DOCKER_IMAGE_REVISION": "2" * 40,
            "FAKE_DOCKER_RUNNER_REF": "e_01_jvae_nmrexp",
            "FAKE_DOCKER_RUNNER_CONTRACT_ID": "magnet.e01.runner.v4",
            "FAKE_DOCKER_RUNNER_TARGET": "cuda13-x86_64",
        }

        result = subprocess.run(
            [
                str(resolver),
                "runner",
                reference,
                input_id,
                "e_01_jvae_nmrexp",
                "magnet.e01.runner.v4",
                "cpu-x86_64",
            ],
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("requires target cpu-x86_64", result.stderr)
        self.assertIn("records cuda13-x86_64", result.stderr)
        self.assertEqual(result.stdout, "")

        forged = subprocess.run(
            [str(resolver), "runner", reference, input_id,
             "e_01_jvae_nmrexp", "magnet.e01.runner.v4", "cpu-x86_64"],
            env=environment | {"FAKE_DOCKER_RUNNER_TARGET": "cpu-x86_64|"},
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(forged.returncode, 2)
        self.assertIn("malformed image metadata", forged.stderr)

    def test_named_deployment_inventory_is_atomic_and_docker_free(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            deployments = root / "config/deployments"
            tools = root / "tools"
            scripts.mkdir(parents=True)
            deployments.mkdir(parents=True)
            tools.mkdir()
            for name in ("operator-input.sh", "provider-deployment.sh", "provider-product-admission.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)

            docker_marker = root / "docker-called"
            docker = tools / "docker"
            docker.write_text(
                '#!/bin/sh\n: > "$FAKE_DOCKER_MARKER"\nexit 99\n',
                encoding="ascii",
            )
            docker.chmod(0o755)
            environment = {
                "PATH": f"{tools}:{os.environ['PATH']}",
                "FAKE_DOCKER_MARKER": str(docker_marker),
            }

            def run(
                *arguments: str,
                additions: dict[str, str] | None = None,
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", str(scripts / "provider-deployment.sh"), *arguments],
                    env=environment | (additions or {}),
                    check=False,
                    capture_output=True,
                    text=True,
                )

            empty = run("list")
            for name in ("zeta", "alpha"):
                marker = deployments / name / "provider.toml"
                marker.parent.mkdir()
                marker.write_text("config\n", encoding="ascii")
            populated = run("list")
            # Sort the malformed name after valid names: empty stdout then
            # proves the inventory is validated before any record is emitted.
            invalid = deployments / "zz.invalid" / "provider.toml"
            invalid.parent.mkdir()
            invalid.write_text("config\n", encoding="ascii")
            malformed = run("list")

            (scripts / "operator-input.sh").unlink()
            unknown = run("unknown")
            unused = run(
                "list",
                additions={"DEPLOYMENT_INPUT_ORIGIN": "command line"},
            )
            docker_was_called = docker_marker.exists()

        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(empty.stdout, "No initialized provider deployments.\n")
        self.assertEqual(empty.stderr, "")
        self.assertEqual(populated.returncode, 0, populated.stderr)
        self.assertEqual(populated.stdout, "DEPLOYMENT=alpha\nDEPLOYMENT=zeta\n")
        self.assertEqual(populated.stderr, "")
        self.assertEqual(malformed.returncode, 2)
        self.assertEqual(malformed.stdout, "")
        self.assertEqual(
            malformed.stderr,
            "DEPLOYMENT must match ^[a-z0-9][a-z0-9_-]*$\n",
        )
        self.assertEqual(unknown.returncode, 2)
        self.assertEqual(unknown.stdout, "")
        self.assertEqual(
            unknown.stderr,
            "unknown repository operation: unknown\n",
        )
        self.assertEqual(unused.returncode, 2)
        self.assertEqual(unused.stdout, "")
        self.assertEqual(
            unused.stderr,
            "DEPLOYMENT is not an input to repository operation 'list'\n",
        )
        self.assertFalse(docker_was_called)

    def test_named_deployment_initialization_is_scoped_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in ("operator-input.sh", "provider-deployment.sh", "provider-product-admission.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)
            product = root / "products/default/provider-deployment.toml"
            product.write_text(
                product.read_text().replace(
                    "]\n",
                    '  "models/other/provider/deployment.toml",\n'
                    '  "models/embedded_fixture/provider/deployment.toml",\n]\n',
                ),
                encoding="ascii",
            )
            target_example = root / "products/default/deployment.toml.example"
            shutil.copy2(
                Path(__file__).parent
                / "fixtures/three-implementation-deployment-targets.toml",
                target_example,
            )
            config = root / "config"
            config.mkdir()
            (config / "provider.toml.example").write_text(
                'product_id = "default"\n# provider config\n', encoding="ascii"
            )
            e01_template = root / "models/e_01_jvae_nmrexp/provider"
            e01_template.mkdir(parents=True, exist_ok=True)
            (e01_template / "e01.toml.example").write_text(
                "E01 config\n", encoding="ascii"
            )
            e02_template = root / "models/e_02_ch_nmrexp/provider"
            e02_template.mkdir(parents=True, exist_ok=True)
            (e02_template / "e02.toml.example").write_text(
                "combined NMR config\n", encoding="ascii"
            )
            other_template = root / "models/other/provider"
            other_template.mkdir(parents=True)
            other_manifest = other_template / "deployment.toml"
            other_manifest_text = (
                'implementation_ref = "other"\n'
                'runner_ref = "other_runner"\n'
            )
            other_manifest.write_text(other_manifest_text, encoding="ascii")
            (other_template / "other.toml.example").write_text(
                "other config\n", encoding="ascii"
            )
            _copy_embedded_fixture_contribution(root)
            embedded_template = root / "models/embedded_fixture/provider"
            endpoint = e01_template / "secrets/openai-chat-completions.d"
            endpoint.mkdir(parents=True)
            (endpoint / "00-remote.toml.example").write_text(
                "endpoint config\n", encoding="ascii"
            )
            other_input = other_template / "secrets/batch-credentials.d"
            other_input.mkdir(parents=True)
            (other_input / "00-local.toml.example").write_text(
                "other input\n", encoding="ascii"
            )
            environment = {
                "PATH": os.environ["PATH"],
                "DEPLOYMENT_INPUT": "local-a",
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
            }
            command = ["bash", str(scripts / "provider-deployment.sh"), "init"]

            def initialize() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    command,
                    env=environment,
                    check=False,
                    capture_output=True,
                    text=True,
                )

            def file_state(path: Path) -> tuple[str, int, int]:
                facts = path.stat()
                return (
                    path.read_text(),
                    facts.st_mode & 0o777,
                    facts.st_ino,
                )

            provider_config = config / "deployments/local-a/provider.toml"
            deployment_targets = config / "deployments/local-a/deployment.toml"
            e01_config = config / "deployments/local-a/implementations/e01.toml"
            e02_config = config / "deployments/local-a/implementations/e02.toml"
            other_config = config / "deployments/local-a/implementations/other.toml"
            embedded_config = (
                config
                / "deployments/local-a/implementations/embedded_fixture.toml"
            )
            installed_example = (
                root
                / "secrets/deployments/local-a/implementations/e01"
                / "openai-chat-completions.d/00-remote.toml.example"
            )
            installed_other_example = (
                root
                / "secrets/deployments/local-a/implementations/other"
                / "batch-credentials.d/00-local.toml.example"
            )
            embedded_private_inputs = (
                root
                / "secrets/deployments/local-a/implementations/embedded_fixture"
            )
            added_source_example = endpoint / "nested/01-added.toml.example"
            installed_added_example = installed_example.parent / (
                "nested/01-added.toml.example"
            )

            other_config.mkdir(parents=True)
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(provider_config.exists())
            self.assertFalse(e01_config.exists())
            self.assertFalse((root / "secrets").exists())
            other_config.rmdir()

            first = initialize()
            self.assertEqual(first.returncode, 0, first.stderr)
            secret_root_stat = (root / "secrets").stat()
            self.assertEqual(secret_root_stat.st_mode & 0o777, 0o700)
            self.assertEqual(secret_root_stat.st_uid, os.getuid())
            self.assertEqual(provider_config.read_text(), 'product_id = "default"\n# provider config\n')
            self.assertEqual(deployment_targets.read_text(), target_example.read_text())
            self.assertEqual(provider_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(e01_config.read_text(), "E01 config\n")
            self.assertEqual(e01_config.stat().st_mode & 0o777, 0o644)
            self.assertTrue(e02_config.is_file())
            self.assertEqual(installed_example.read_text(), "endpoint config\n")
            self.assertEqual(installed_example.stat().st_mode & 0o777, 0o600)
            self.assertEqual(other_config.read_text(), "other config\n")
            self.assertEqual(installed_other_example.read_text(), "other input\n")
            self.assertEqual(
                embedded_config.read_bytes(),
                (embedded_template / "embedded_fixture.toml.example").read_bytes(),
            )
            self.assertEqual(embedded_private_inputs.stat().st_mode & 0o777, 0o700)
            self.assertNotIn("embedded_fixture", deployment_targets.read_text())
            installed_example_state = file_state(installed_example)

            provider_config.write_text('product_id = "default"\n# operator config\n', encoding="ascii")
            provider_config.chmod(0o664)
            provider_config_inode = provider_config.stat().st_ino
            operator_targets = target_example.read_text() + "# operator targets\n"
            deployment_targets.write_text(operator_targets, encoding="ascii")
            deployment_targets.chmod(0o664)
            deployment_targets_inode = deployment_targets.stat().st_ino
            e01_config.write_text("operator E01 config\n", encoding="ascii")
            e01_config.chmod(0o664)
            e01_config_inode = e01_config.stat().st_ino
            embedded_config.write_text(
                "operator embedded fixture config\n", encoding="ascii"
            )
            embedded_config.chmod(0o664)
            embedded_config_inode = embedded_config.stat().st_ino
            (endpoint / "00-remote.toml.example").write_text(
                "updated endpoint config\n", encoding="ascii"
            )
            (other_input / "00-local.toml.example").write_text(
                "updated other input\n", encoding="ascii"
            )
            added_source_example.parent.mkdir()
            added_source_example.write_text(
                "added endpoint config\n", encoding="ascii"
            )
            second = initialize()
            self.assertEqual(second.returncode, 0, second.stderr)
            retained_root_stat = (root / "secrets").stat()
            self.assertEqual(retained_root_stat.st_ino, secret_root_stat.st_ino)
            self.assertEqual(retained_root_stat.st_mode & 0o777, 0o700)
            self.assertEqual(provider_config.read_text(), 'product_id = "default"\n# operator config\n')
            self.assertEqual(provider_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(provider_config.stat().st_ino, provider_config_inode)
            self.assertEqual(deployment_targets.read_text(), operator_targets)
            self.assertEqual(deployment_targets.stat().st_mode & 0o777, 0o644)
            self.assertEqual(
                deployment_targets.stat().st_ino, deployment_targets_inode
            )
            self.assertEqual(e01_config.read_text(), "operator E01 config\n")
            self.assertEqual(e01_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(e01_config.stat().st_ino, e01_config_inode)
            self.assertEqual(
                embedded_config.read_text(), "operator embedded fixture config\n"
            )
            self.assertEqual(embedded_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(embedded_config.stat().st_ino, embedded_config_inode)
            self.assertEqual(file_state(installed_example), installed_example_state)
            self.assertEqual(
                installed_added_example.read_text(), "added endpoint config\n"
            )
            self.assertEqual(installed_added_example.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                installed_added_example.parent.stat().st_mode & 0o777, 0o700
            )
            self.assertEqual(
                installed_other_example.read_text(), "other input\n"
            )
            provider_state = file_state(provider_config)
            deployment_targets_state = file_state(deployment_targets)
            e01_state = file_state(e01_config)
            example_state = file_state(installed_example)
            added_example_state = file_state(installed_added_example)
            other_state = file_state(other_config)
            other_example_state = file_state(installed_other_example)
            embedded_state = file_state(embedded_config)
            third = initialize()

            self.assertEqual(third.returncode, 0, third.stderr)
            self.assertEqual(file_state(provider_config), provider_state)
            self.assertEqual(
                file_state(deployment_targets), deployment_targets_state
            )
            self.assertEqual(file_state(e01_config), e01_state)
            self.assertEqual(file_state(installed_example), example_state)
            self.assertEqual(file_state(installed_added_example), added_example_state)
            self.assertEqual(file_state(other_config), other_state)
            self.assertEqual(file_state(installed_other_example), other_example_state)
            self.assertEqual(file_state(embedded_config), embedded_state)

    def test_g01_initialization_retains_one_product_and_rejects_partial_mismatch(self) -> None:
        """A retained config cannot acquire another product's targets or inputs."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            _copy_default_product_deployment(root)
            for relative in (
                "scripts/operator-input.sh", "scripts/provider-deployment.sh",
                "products/g01_local/provider-deployment.toml",
                "products/g01_local/deployment.toml.example",
                "products/g01_local/provider.toml.example",
                "models/g_01_nmr_forward/provider/deployment.toml",
                "models/g_01_nmr_forward/provider/g01.toml.example",
                "config/provider.toml.example",
            ):
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REVIEWED_ROOT / relative, destination)
            (root / "secrets").mkdir()
            environment = {
                "PATH": os.environ["PATH"], "DEPLOYMENT_INPUT": "local-g01",
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
                "PRODUCT_INPUT": "g01_local", "PRODUCT_INPUT_ORIGIN": "command line",
            }

            def initialize() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", str(root / "scripts/provider-deployment.sh"), "init"],
                    env=environment, capture_output=True, text=True, check=False,
                )

            config_directory = root / "config/deployments/local-g01"
            config_directory.mkdir(parents=True)
            provider_config = config_directory / "provider.toml"
            targets = config_directory / "deployment.toml"
            foreign_config = (root / "config/provider.toml.example").read_bytes()
            provider_config.write_bytes(foreign_config)
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("existing provider.toml selects a different product", rejected.stderr)
            self.assertEqual(provider_config.read_bytes(), foreign_config)
            self.assertFalse(targets.exists())
            self.assertFalse((root / "secrets/deployments").exists())
            provider_config.unlink()
            declaration = root / "products/g01_local/provider-deployment.toml"
            reviewed_declaration = declaration.read_text()
            declaration.write_text(reviewed_declaration.replace(
                "products/g01_local/provider.toml.example", "config/provider.toml.example"
            ))
            rejected_template = initialize()
            self.assertEqual(rejected_template.returncode, 2, rejected_template.stderr)
            self.assertIn("config example names a different product", rejected_template.stderr)
            self.assertFalse(provider_config.exists())
            self.assertFalse(targets.exists())
            self.assertFalse((root / "secrets/deployments").exists())
            declaration.write_text(reviewed_declaration)
            accepted = initialize()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(provider_config.read_bytes(), (root / "products/g01_local/provider.toml.example").read_bytes())
            self.assertEqual(targets.read_bytes(), (root / "products/g01_local/deployment.toml.example").read_bytes())
            self.assertEqual(set(tomllib.loads(provider_config.read_text())["implementations"]), {"g01"})
            self.assertEqual({p.name for p in (config_directory / "implementations").iterdir()}, {"g01.toml"})
            retained = provider_config.read_bytes(), provider_config.stat().st_ino
            again = initialize()
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((provider_config.read_bytes(), provider_config.stat().st_ino), retained)
            observed_environment = environment | {
                "PATH": f"/test-tools:{os.environ['PATH']}",
                "PRODUCT_INPUT_ORIGIN": "undefined",
                "FAKE_DOCKER_LOG": str(root / "docker.log"),
            }
            runner_id = "8" * 64
            logs = subprocess.run(
                ["bash", str(root / "scripts/provider-deployment.sh"), "runner-logs"],
                env=observed_environment | {
                    "IMPLEMENTATION_INPUT": "g01", "IMPLEMENTATION_INPUT_ORIGIN": "command line",
                    "FAKE_DOCKER_PS_OUTPUT": f"{runner_id}\t{root}",
                }, capture_output=True, text=True, check=False,
            )
            self.assertEqual(logs.returncode, 0, logs.stderr)
            self.assertIn("label=com.docker.compose.service=runner-g01", (root / "docker.log").read_text())
            status = subprocess.run(
                ["bash", str(root / "scripts/provider-deployment.sh"), "status"],
                env=observed_environment | {"FAKE_DOCKER_PS_OUTPUT": "\t".join((
                    "service=runner-g01", "oneoff=False", "deployment=local-g01",
                    f"id={runner_id}", f"image=sha256:{'1' * 64}",
                    f"inputs=sha256:{'2' * 64}", f"revision={'3' * 40}",
                    "target=cpu-x86_64", "state=exited", "status=Exited", f"checkout={root}",
                ))}, capture_output=True, text=True, check=False,
            )
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("runner-g01", status.stdout)
            self.assertNotIn("runner-e01", status.stdout)
            targets.write_text('schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n')
            targets.chmod(0o664)
            mismatched_targets = targets.read_bytes(), targets.stat().st_ino, targets.stat().st_mode
            rejected_targets = initialize()
            self.assertEqual(rejected_targets.returncode, 2, rejected_targets.stderr)
            self.assertEqual((targets.read_bytes(), targets.stat().st_ino, targets.stat().st_mode), mismatched_targets)
            self.assertEqual((provider_config.read_bytes(), provider_config.stat().st_ino), retained)

    def test_proart_initialization_retains_three_lanes_and_operator_edits(self) -> None:
        """A retained config cannot acquire another product's targets or inputs."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            _copy_default_product_deployment(root)
            for relative in (
                "scripts/operator-input.sh", "scripts/provider-deployment.sh",
                "products/proart/provider-deployment.toml",
                "products/proart/deployment.toml.example",
                "products/proart/provider.toml.example",
                "models/e_01_jvae_nmrexp/provider/e01.toml.example",
                "models/e_02_ch_nmrexp/provider/deployment.toml",
                "models/e_02_ch_nmrexp/provider/e02.toml.example",
                "models/g_01_nmr_forward/provider/deployment.toml",
                "models/g_01_nmr_forward/provider/g01.toml.example",
                "config/provider.toml.example",
            ):
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(REVIEWED_ROOT / relative, destination)
            (root / "secrets").mkdir()
            environment = {
                "PATH": os.environ["PATH"], "DEPLOYMENT_INPUT": "local-proart",
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
                "PRODUCT_INPUT": "proart", "PRODUCT_INPUT_ORIGIN": "command line",
            }

            def initialize() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", str(root / "scripts/provider-deployment.sh"), "init"],
                    env=environment, capture_output=True, text=True, check=False,
                )

            config_directory = root / "config/deployments/local-proart"
            config_directory.mkdir(parents=True)
            provider_config = config_directory / "provider.toml"
            targets = config_directory / "deployment.toml"
            foreign_config = (root / "config/provider.toml.example").read_bytes()
            provider_config.write_bytes(foreign_config)
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("existing provider.toml selects a different product", rejected.stderr)
            self.assertEqual(provider_config.read_bytes(), foreign_config)
            self.assertFalse(targets.exists())
            self.assertFalse((root / "secrets/deployments").exists())
            provider_config.unlink()
            declaration = root / "products/proart/provider-deployment.toml"
            reviewed_declaration = declaration.read_text()
            declaration.write_text(reviewed_declaration.replace(
                "products/proart/provider.toml.example", "config/provider.toml.example"
            ))
            rejected_template = initialize()
            self.assertEqual(rejected_template.returncode, 2, rejected_template.stderr)
            self.assertIn("config example names a different product", rejected_template.stderr)
            self.assertFalse(provider_config.exists())
            self.assertFalse(targets.exists())
            self.assertFalse((root / "secrets/deployments").exists())
            declaration.write_text(reviewed_declaration)
            accepted = initialize()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(provider_config.read_bytes(), (root / "products/proart/provider.toml.example").read_bytes())
            self.assertEqual(targets.read_bytes(), (root / "products/proart/deployment.toml.example").read_bytes())
            self.assertEqual(set(tomllib.loads(provider_config.read_text())["implementations"]), {"e01", "e02", "g01"})
            self.assertEqual({p.name for p in (config_directory / "implementations").iterdir()}, {"e01.toml", "e02.toml", "g01.toml"})
            provider_config.write_bytes(provider_config.read_bytes() + b"\n# retained operator edit\n")
            retained = provider_config.read_bytes(), provider_config.stat().st_ino
            again = initialize()
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((provider_config.read_bytes(), provider_config.stat().st_ino), retained)
            self.assertEqual(tomllib.loads(targets.read_text())["implementations"], {
                ref: {"target": "cpu-x86_64"} for ref in ("e01", "e02", "g01")
            })

    def test_saved_product_admission_has_no_default_fallback_or_registry(self) -> None:
        """Named product authority must survive additions and reject damaged state."""
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            _copy_default_product_deployment(root)
            shutil.copy2(REVIEWED_ROOT / "scripts/operator-input.sh", root / "scripts/operator-input.sh")
            declaration = root / "products/next_product/provider-deployment.toml"
            declaration.parent.mkdir(parents=True)
            declaration.write_text('product_id = "next_product"\nimplementation_manifests = []\n')
            _copy_named_targets(root, "saved")
            targets = root / "config/deployments/saved/deployment.toml"
            command = ['bash', '-c', 'source "$1/scripts/operator-input.sh"; source "$1/scripts/provider-product-admission.sh"; read_deployment_product "$1" saved', 'bash', str(root)]
            for product, expected_status in (("default", 0), ("next_product", 0), ("missing", 2), ("../default", 2)):
                targets.write_text(f'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "{product}"\n')
                result = subprocess.run(command, capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, expected_status, result.stderr)
                self.assertEqual(result.stdout, f"{product}\n" if expected_status == 0 else "")
            for raw in ('schema_id = "wrong"\nproduct_id = "default"\n', 'product_id = "default"\n', 'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = 1\n'):
                targets.write_text(raw)
                result = subprocess.run(command, capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
            targets.write_text('schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "next_product"\n')
            declaration.write_text('product_id = "default"\n')
            mismatched = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(mismatched.returncode, 2)
            declaration.unlink()
            declaration.symlink_to(root / "products/default/provider-deployment.toml")
            linked = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(linked.returncode, 2)
            targets.unlink()
            missing = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(missing.returncode, 2)
            targets.symlink_to(root / "products/default/deployment.toml.example")
            linked_targets = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(linked_targets.returncode, 2)

    def test_named_deployment_status_is_atomic_and_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in ("operator-input.sh", "provider-deployment.sh", "provider-product-admission.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)

            deployment = "orphan-a"
            _copy_named_targets(root, deployment)
            provider_id = "1" * 64
            runner_id = "2" * 64
            oneoff_id = "3" * 64
            image_id = f"sha256:{'4' * 64}"
            input_id = f"sha256:{'5' * 64}"
            revision = "6" * 40
            docker_log = root / "docker.log"

            def container_row(
                service: str,
                oneoff: str,
                container_id: str,
                state: str,
                target: str = "cpu-x86_64",
            ) -> str:
                return "\t".join(
                    (
                        f"service={service}",
                        f"oneoff={oneoff}",
                        f"deployment={deployment}",
                        f"id={container_id}",
                        f"image={image_id}",
                        f"inputs={input_id}",
                        f"revision={revision}",
                        f"target={target}",
                        f"state={state}",
                        f"status={'Up' if state == 'running' else 'Exited'}",
                        f"checkout={root}",
                    )
                )

            rows = (
                container_row("provider", "False", provider_id, "running"),
                container_row("runner-e01", "False", runner_id, "running"),
                container_row("provider", "True", oneoff_id, "exited"),
            )
            base_environment = {
                "PATH": f"/test-tools:{os.environ['PATH']}",
                "DEPLOYMENT_INPUT": deployment,
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
                "FAKE_DOCKER_LOG": str(docker_log),
            }

            def status(
                **additions: str,
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", str(scripts / "provider-deployment.sh"), "status"],
                    env=base_environment | additions,
                    check=False,
                    capture_output=True,
                    text=True,
                )

            project = f"magnet-deploy-provider-{deployment}"
            expected_container_query = (
                "ps -a --no-trunc "
                f"--filter label=com.docker.compose.project={project} --format "
                'service={{.Label "com.docker.compose.service"}}\t'
                'oneoff={{.Label "com.docker.compose.oneoff"}}\t'
                'deployment={{.Label "io.magnet.deployment"}}\t'
                "id={{.ID}}\timage={{.Image}}\t"
                'inputs={{.Label "io.magnet.image.input-id"}}\t'
                'revision={{.Label "org.opencontainers.image.revision"}}\t'
                'target={{.Label "io.magnet.runner.target"}}\t'
                "state={{.State}}\tstatus={{.Status}}\t"
                'checkout={{.Label "com.docker.compose.project.working_dir"}}'
            )
            expected_volume_query = (
                "volume ls "
                f"--filter label=com.docker.compose.project={project} --format "
                '{{.Name}}\t{{.Label "com.docker.compose.project"}}\t'
                '{{.Label "io.magnet.deployment"}}'
            )

            def assert_observation_commands(
                commands: list[str],
                expected_count: int,
            ) -> None:
                self.assertEqual(len(commands), expected_count)
                self.assertEqual(commands[0], expected_container_query)
                if expected_count >= 2:
                    self.assertEqual(commands[1], expected_volume_query)
                if expected_count == 3:
                    self.assertEqual(
                        commands[2],
                        f"exec {provider_id} magnet-provider-product status",
                    )

            valid = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(rows),
                FAKE_DOCKER_VOLUME_OUTPUT=(
                    f"{project}_provider-lifetime\t{project}\t{deployment}\n"
                    f"magnet-deploy-provider-{deployment}_runner-session-e01\t"
                    f"magnet-deploy-provider-{deployment}\t{deployment}"
                ),
                FAKE_DOCKER_EXEC_OUTPUT="ready\n",
            )
            valid_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            empty = status()
            empty_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            malformed = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join((*rows, "malformed")),
            )
            malformed_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            bad_volume = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(rows),
                FAKE_DOCKER_VOLUME_OUTPUT="malformed",
            )
            bad_volume_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            bad_lifecycle = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(rows),
                FAKE_DOCKER_VOLUME_OUTPUT=(
                    f"magnet-deploy-provider-{deployment}_runner-session-e01\t"
                    f"{project}\t{deployment}"
                ),
                FAKE_DOCKER_EXEC_OUTPUT="ready\nstopping\n",
            )
            bad_lifecycle_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            failed = status(FAKE_DOCKER_PS_STATUS="7")
            failed_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            vanished_route = status(
                FAKE_DOCKER_PS_OUTPUT=container_row(
                    "api", "False", "a" * 64, "running", target="",
                ),
                FAKE_ROUTE_INSPECTION="\t".join((
                    project, "proxy", "binding", deployment,
                    str(root / "secrets" / "deployments" / deployment /
                        "bundles" / "generation-old" / "compose.yml"),
                    image_id,
                )),
            )
            docker_log.unlink()
            route_path = (root / "secrets" / "deployments" / deployment /
                          "bundles" / "generation-old" / "compose.yml")
            route_path.parent.mkdir(parents=True)
            route_path.write_text("services: {}\n")
            route_receipt = "\t".join(
                (project, "proxy", "binding", deployment, str(route_path), image_id)
            )
            route_row = container_row("api", "False", "a" * 64, "running", target="")
            inspect_failed = status(
                FAKE_DOCKER_PS_OUTPUT=route_row, FAKE_ROUTE_INSPECTION=route_receipt,
                FAKE_ROUTE_INSPECTION_STATUS="7",
            )
            docker_log.unlink()
            inspect_interrupted = status(
                FAKE_DOCKER_PS_OUTPUT=route_row, FAKE_ROUTE_INSPECTION=route_receipt,
                FAKE_ROUTE_INSPECTION_STATUS="130",
            )
            docker_log.unlink()
            compose_failed = status(
                FAKE_DOCKER_PS_OUTPUT=route_row, FAKE_ROUTE_INSPECTION=route_receipt,
                FAKE_DOCKER_COMPOSE_CONFIG_JSON_STATUS="7",
            )
            docker_log.unlink()
            compose_interrupted = status(
                FAKE_DOCKER_PS_OUTPUT=route_row, FAKE_ROUTE_INSPECTION=route_receipt,
                FAKE_DOCKER_COMPOSE_CONFIG_JSON_STATUS="143",
            )
            docker_log.unlink()
            foreign_route = status(
                FAKE_DOCKER_PS_OUTPUT=route_row,
                FAKE_ROUTE_INSPECTION=route_receipt.replace(project, "foreign-project", 1),
            )
            docker_log.unlink()
            _select_two_implementation_product(root)
            other_runner = container_row(
                "runner-other", "False", "7" * 64, "running"
            )
            multi_runner = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join((*rows, other_runner)),
                FAKE_DOCKER_EXEC_OUTPUT="ready\n",
            )
            multi_runner_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            duplicate_runner = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(
                    (*rows, other_runner, other_runner)
                ),
            )
            duplicate_runner_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            unknown_runner = status(
                FAKE_DOCKER_PS_OUTPUT=container_row(
                    "runner-unknown", "False", "8" * 64, "running"
                ),
            )
            unknown_runner_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            _select_mixed_product(root)
            mixed = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(rows[:2]),
                FAKE_DOCKER_EXEC_OUTPUT="ready\n",
            )
            mixed_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            invented_embedded = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(
                    (*rows[:2], container_row(
                        "runner-embedded_fixture", "False", "9" * 64, "running"
                    ))
                ),
            )
            invented_embedded_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            _select_runnerless_product(root)
            provider_only_row = container_row(
                "provider", "False", provider_id, "running", target=""
            )
            provider_only = status(
                FAKE_DOCKER_PS_OUTPUT=provider_only_row,
                FAKE_DOCKER_VOLUME_OUTPUT=f"{project}_provider-lifetime\t{project}\t{deployment}",
                FAKE_DOCKER_EXEC_OUTPUT="ready\n",
            )
            provider_only_commands = docker_log.read_text().splitlines()

        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(
            valid.stdout,
            "\n".join(rows)
            + "\nprovider lifecycle note: 1 Compose one-off container record(s) "
            "shown above; excluded from durable service state\n"
            f"volume={project}_provider-lifetime\tdeployment={deployment}\n"
            f"volume=magnet-deploy-provider-{deployment}_runner-session-e01\t"
            f"deployment={deployment}\nready\n",
        )
        assert_observation_commands(valid_commands, 3)
        self.assertNotIn(oneoff_id, "\n".join(valid_commands))

        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(
            empty.stdout,
            "provider lifecycle record unavailable: no running durable "
            "provider container\n",
        )
        assert_observation_commands(empty_commands, 2)

        self.assertEqual(malformed.returncode, 2)
        self.assertEqual(malformed.stdout, "")
        self.assertIn("unrecognized container record", malformed.stderr)
        assert_observation_commands(malformed_commands, 1)

        self.assertEqual(bad_volume.returncode, 2)
        self.assertEqual(bad_volume.stdout, "")
        self.assertIn("unrecognized volume record", bad_volume.stderr)
        assert_observation_commands(bad_volume_commands, 2)

        self.assertEqual(bad_lifecycle.returncode, 2)
        self.assertEqual(bad_lifecycle.stdout, "")
        self.assertIn("unrecognized lifecycle record", bad_lifecycle.stderr)
        assert_observation_commands(bad_lifecycle_commands, 3)

        self.assertEqual(failed.returncode, 7)
        self.assertEqual(failed.stdout, "")
        self.assertIn("Docker could not inspect deployment project", failed.stderr)
        assert_observation_commands(failed_commands, 1)
        self.assertEqual(vanished_route.returncode, 2)
        self.assertEqual(vanished_route.stdout, "")
        self.assertIn("route or its deployment snapshot", vanished_route.stderr)
        self.assertNotIn("unknown service", vanished_route.stderr)
        for result in (inspect_failed, compose_failed):
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertIn("route or its deployment snapshot", result.stderr)
            self.assertNotIn("unknown service", result.stderr)
        self.assertEqual(inspect_interrupted.returncode, 130)
        self.assertEqual(compose_interrupted.returncode, 143, compose_interrupted.stderr)
        self.assertEqual(foreign_route.returncode, 2)
        self.assertIn("unknown service", foreign_route.stderr)
        self.assertEqual(multi_runner.returncode, 0, multi_runner.stderr)
        self.assertIn("service=runner-e01", multi_runner.stdout)
        self.assertIn("service=runner-other", multi_runner.stdout)
        assert_observation_commands(multi_runner_commands, 3)
        self.assertEqual(duplicate_runner.returncode, 2)
        self.assertEqual(duplicate_runner.stdout, "")
        self.assertIn("runner service runner-other", duplicate_runner.stderr)
        assert_observation_commands(duplicate_runner_commands, 1)
        self.assertEqual(unknown_runner.returncode, 2)
        self.assertEqual(unknown_runner.stdout, "")
        self.assertIn("unknown service", unknown_runner.stderr)
        assert_observation_commands(unknown_runner_commands, 1)
        self.assertEqual(mixed.returncode, 0, mixed.stderr)
        self.assertIn("service=runner-e01", mixed.stdout)
        self.assertNotIn("service=runner-embedded_fixture", mixed.stdout)
        assert_observation_commands(mixed_commands, 3)
        self.assertEqual(invented_embedded.returncode, 2)
        self.assertIn("unknown service", invented_embedded.stderr)
        assert_observation_commands(invented_embedded_commands, 1)
        self.assertEqual(provider_only.returncode, 0, provider_only.stderr)
        self.assertIn("service=provider", provider_only.stdout)
        self.assertIn(f"volume={project}_provider-lifetime\tdeployment={deployment}\n", provider_only.stdout)
        self.assertNotIn("service=runner-", provider_only.stdout)
        self.assertTrue(provider_only.stdout.endswith("ready\n"))
        assert_observation_commands(provider_only_commands, 3)

    def test_named_deployment_logs_follow_one_owned_container(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in ("operator-input.sh", "provider-deployment.sh", "provider-product-admission.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)

            deployment = "orphan-a"
            _copy_named_targets(root, deployment)
            project = f"magnet-deploy-provider-{deployment}"
            provider_id = "7" * 64
            runner_id = "8" * 64
            candidate_id = "9" * 64
            docker_log = root / "docker.log"
            environment = {
                "PATH": f"/test-tools:{os.environ['PATH']}",
                "DEPLOYMENT_INPUT": deployment,
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
                "FAKE_DOCKER_LOG": str(docker_log),
            }

            def run_logs(
                action: str,
                **additions: str,
            ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
                completed = subprocess.run(
                    ["bash", str(scripts / "provider-deployment.sh"), action],
                    env=environment | additions,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                commands = (
                    docker_log.read_text().splitlines()
                    if docker_log.exists()
                    else []
                )
                docker_log.unlink(missing_ok=True)
                return completed, commands

            provider, provider_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_PS_OUTPUT=f"{provider_id}\t{root}",
                FAKE_DOCKER_LOGS_OUTPUT="provider line\n",
                FAKE_DOCKER_LOGS_STATUS="9",
            )
            runner, runner_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="e01",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
                FAKE_DOCKER_PS_OUTPUT=f"{runner_id}\t{root}",
                FAKE_DOCKER_LOGS_OUTPUT="runner line\n",
            )
            missing_implementation, missing_implementation_commands = run_logs(
                "runner-logs",
            )
            unknown_implementation, unknown_implementation_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="unknown",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
            )
            _select_two_implementation_product(root)
            other_runner, other_runner_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="other",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
                FAKE_DOCKER_PS_OUTPUT=f"{'6' * 64}\t{root}",
                FAKE_DOCKER_LOGS_OUTPUT="other runner line\n",
            )
            missing, missing_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_CANDIDATE_OUTPUT=(
                    f"{candidate_id}\trunning\tmagnet-deploy-provider-other-a\t"
                    f"{root}\tother-a"
                ),
            )
            candidate_failed, candidate_failed_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_CANDIDATE_STATUS="7",
            )
            candidate_cancelled, candidate_cancelled_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_CANDIDATE_STATUS="130",
            )
            multiple, multiple_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="e01",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
                FAKE_DOCKER_PS_OUTPUT=(
                    f"{runner_id}\t{root}\n{candidate_id}\t{root}"
                ),
            )
            runner_missing, runner_missing_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="e01",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
                FAKE_DOCKER_CANDIDATE_OUTPUT=(
                    f"{candidate_id}\trunning\tmagnet-deploy-provider-other-a\t"
                    f"{root}\tother-a"
                ),
            )
            malformed, malformed_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_PS_OUTPUT="malformed",
            )
            foreign, foreign_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_PS_OUTPUT=f"{provider_id}\t/other/checkout",
            )
            failed, failed_commands = run_logs(
                "provider-logs",
                FAKE_DOCKER_PS_STATUS="7",
            )
            unused_cases = []
            for origin in (
                "RUNNER_INPUT_ORIGIN",
                "TARGET_INPUT_ORIGIN",
                "GPU_DEVICE_INPUT_ORIGIN",
                "IMPLEMENTATION_INPUT_ORIGIN",
            ):
                completed, commands = run_logs(
                    "provider-logs",
                    **{origin: "command line"},
                )
                unused_cases.append((origin, completed, commands))
            _select_mixed_product(root)
            embedded_runner, embedded_runner_commands = run_logs(
                "runner-logs",
                IMPLEMENTATION_INPUT="embedded_fixture",
                IMPLEMENTATION_INPUT_ORIGIN="command line",
            )
            _select_runnerless_product(root)
            no_runner, no_runner_commands = run_logs("runner-logs")

        def expected_selection(service: str) -> str:
            return (
                "ps -a --no-trunc "
                f"--filter label=com.docker.compose.project={project} "
                f"--filter label=com.docker.compose.service={service} "
                f"--filter label=io.magnet.deployment={deployment} "
                "--filter label=com.docker.compose.oneoff=False --format "
                r'{{.ID}}\t{{.Label "com.docker.compose.project.working_dir"}}'
            )

        def expected_candidate_query(service: str) -> str:
            return (
                "ps -a --no-trunc "
                f"--filter label=com.docker.compose.service={service} "
                "--filter label=com.docker.compose.oneoff=False --format "
                r'{{.ID}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}\t'
                r'{{.Label "com.docker.compose.project.working_dir"}}\t'
                '{{.Label "io.magnet.deployment"}}'
            )

        def assert_not_followed(completed: subprocess.CompletedProcess[str]) -> None:
            self.assertEqual(completed.stdout, "")
            self.assertNotIn("Following ", completed.stderr)

        self.assertEqual(provider.returncode, 9)
        self.assertEqual(provider.stdout, "provider line\n")
        self.assertIn("Following provider logs", provider.stderr)
        self.assertIn("healthy idle polling is intentionally silent", provider.stderr)
        self.assertEqual(
            provider_commands,
            [
                expected_selection("provider"),
                f"logs --follow --timestamps --tail 200 {provider_id}",
            ],
        )

        self.assertEqual(runner.returncode, 0, runner.stderr)
        self.assertEqual(runner.stdout, "runner line\n")
        self.assertIn("Following runner logs", runner.stderr)
        self.assertNotIn("healthy idle polling", runner.stderr)
        self.assertEqual(
            runner_commands,
            [
                expected_selection("runner-e01"),
                f"logs --follow --timestamps --tail 200 {runner_id}",
            ],
        )

        self.assertEqual(missing_implementation.returncode, 2)
        self.assertIn("IMPLEMENTATION must be set", missing_implementation.stderr)
        self.assertIn("IMPLEMENTATION=e01", missing_implementation.stderr)
        assert_not_followed(missing_implementation)
        self.assertEqual(missing_implementation_commands, [])

        self.assertEqual(unknown_implementation.returncode, 2)
        self.assertIn("IMPLEMENTATION must select", unknown_implementation.stderr)
        assert_not_followed(unknown_implementation)
        self.assertEqual(unknown_implementation_commands, [])

        self.assertEqual(other_runner.returncode, 0, other_runner.stderr)
        self.assertEqual(other_runner.stdout, "other runner line\n")
        self.assertEqual(
            other_runner_commands,
            [
                expected_selection("runner-other"),
                f"logs --follow --timestamps --tail 200 {'6' * 64}",
            ],
        )

        self.assertEqual(missing.returncode, 2)
        self.assertIn("has no provider container", missing.stderr)
        self.assertIn("make provider/logs DEPLOYMENT=other-a", missing.stderr)
        assert_not_followed(missing)
        self.assertEqual(
            missing_commands,
            [expected_selection("provider"), expected_candidate_query("provider")],
        )

        self.assertEqual(candidate_failed.returncode, 2)
        self.assertIn("Potential provider containers unavailable", candidate_failed.stderr)
        assert_not_followed(candidate_failed)
        self.assertEqual(
            candidate_failed_commands,
            [expected_selection("provider"), expected_candidate_query("provider")],
        )

        self.assertEqual(candidate_cancelled.returncode, 130)
        assert_not_followed(candidate_cancelled)
        self.assertEqual(
            candidate_cancelled_commands,
            [expected_selection("provider"), expected_candidate_query("provider")],
        )

        self.assertEqual(multiple.returncode, 2)
        self.assertIn("does not identify exactly one runner", multiple.stderr)
        assert_not_followed(multiple)
        self.assertEqual(
            multiple_commands,
            [
                expected_selection("runner-e01"),
                expected_candidate_query("runner-e01"),
            ],
        )

        self.assertEqual(runner_missing.returncode, 2)
        self.assertIn(
            "make runner/logs DEPLOYMENT=other-a IMPLEMENTATION=e01",
            runner_missing.stderr,
        )
        assert_not_followed(runner_missing)
        self.assertEqual(
            runner_missing_commands,
            [
                expected_selection("runner-e01"),
                expected_candidate_query("runner-e01"),
            ],
        )

        self.assertEqual(malformed.returncode, 2)
        self.assertIn("unrecognized log-container record", malformed.stderr)
        assert_not_followed(malformed)
        self.assertEqual(malformed_commands, [expected_selection("provider")])

        self.assertEqual(foreign.returncode, 2)
        self.assertIn("does not belong to this checkout", foreign.stderr)
        assert_not_followed(foreign)
        self.assertEqual(foreign_commands, [expected_selection("provider")])

        self.assertEqual(failed.returncode, 7)
        self.assertIn("Docker could not inspect deployment project", failed.stderr)
        assert_not_followed(failed)
        self.assertEqual(failed_commands, [expected_selection("provider")])

        for origin, completed, commands in unused_cases:
            with self.subTest(origin=origin):
                self.assertEqual(completed.returncode, 2)
                self.assertIn(origin.removesuffix("_INPUT_ORIGIN"), completed.stderr)
                assert_not_followed(completed)
                self.assertEqual(commands, [])
        self.assertEqual(embedded_runner.returncode, 2)
        self.assertIn(
            "one runner-backed provider implementation",
            embedded_runner.stderr,
        )
        assert_not_followed(embedded_runner)
        self.assertEqual(embedded_runner_commands, [])
        self.assertEqual(no_runner.returncode, 2)
        self.assertIn(
            "selected product declares no runner-backed implementation",
            no_runner.stderr,
        )
        assert_not_followed(no_runner)
        self.assertEqual(no_runner_commands, [])

    def test_named_deployment_down_preserves_owned_state_and_failure_truth(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            compose = root / "compose"
            scripts.mkdir(parents=True)
            compose.mkdir()
            runtime_directory = Path(temporary_directory) / "runtime"
            runtime_directory.mkdir(mode=0o700)
            for name in ("operator-input.sh", "provider-deployment.sh", "provider-product-admission.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            shutil.copy2(
                REVIEWED_ROOT / "compose/provider-teardown.yml",
                compose / "provider-teardown.yml",
            )

            deployment = "down-a"
            project = f"magnet-deploy-provider-{deployment}"
            provider_id = "a" * 64
            runner_id = "b" * 64
            oneoff_id = "c" * 64
            duplicate_provider_id = "d" * 64
            docker_log = root / "docker.log"
            environment = {
                "PATH": f"/test-tools:{os.environ['PATH']}",
                "DEPLOYMENT_INPUT": deployment,
                "DEPLOYMENT_INPUT_ORIGIN": "command line",
                "FAKE_DOCKER_LOG": str(docker_log),
                "XDG_RUNTIME_DIR": str(runtime_directory),
            }

            def run_down(
                **additions: str,
            ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
                completed = subprocess.run(
                    ["bash", str(scripts / "provider-deployment.sh"), "down"],
                    env=environment | additions,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                commands = (
                    docker_log.read_text().splitlines()
                    if docker_log.exists()
                    else []
                )
                docker_log.unlink(missing_ok=True)
                return completed, commands

            owned = "\n".join(
                (
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\trunning",
                    f"{runner_id}\trunner\t{project}\t{root}\t{deployment}\tFalse\trunning",
                    f"{oneoff_id}\tretired-check\t{project}\t{root}\t{deployment}\tTrue\texited",
                    f"{duplicate_provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\texited",
                )
            )
            succeeded, succeeded_commands = run_down(FAKE_DOCKER_PS_OUTPUT=owned)
            two_running, two_running_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned.replace(
                    f"{duplicate_provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\texited",
                    f"{duplicate_provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\trunning",
                )
            )
            second_provider_failed, second_provider_failed_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_STOPPED_STATE_BY_ID=(
                    f"{provider_id}=exited\t0\tfalse\n"
                    f"{duplicate_provider_id}=exited\t137\tfalse"
                ),
            )
            empty, empty_commands = run_down()
            inspection_failed, inspection_failed_commands = run_down(
                FAKE_DOCKER_PS_STATUS="7"
            )
            stop_failed, stop_failed_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_STOP_STATUS="8",
            )
            stop_cancelled, stop_cancelled_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_STOP_STATUS="130",
            )
            stop_timed_out, stop_timed_out_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_STOP_STATUS="124",
            )
            unconfirmed_stops = []
            for label, stopped in (
                ("still running", "running\t0\tfalse"),
                ("forced exit", "exited\t137\tfalse"),
                ("OOM exit", "exited\t137\ttrue"),
                ("OOM with zero exit", "exited\t0\ttrue"),
                ("returned to created", "created\t0\tfalse"),
                ("malformed", "exited\t0"),
            ):
                completed, commands = run_down(
                    FAKE_DOCKER_PS_OUTPUT=owned,
                    FAKE_DOCKER_STOPPED_STATE_OUTPUT=stopped,
                )
                unconfirmed_stops.append((label, completed, commands))
            stop_unreadable, stop_unreadable_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_INSPECT_STATUS="7",
            )
            unclean_initial_states = []
            for initial in ("created", "restarting", "paused", "removing", "exited", "dead"):
                snapshot = owned.replace(
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\trunning",
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\t{initial}",
                )
                completed, commands = run_down(
                    FAKE_DOCKER_PS_OUTPUT=snapshot,
                    FAKE_DOCKER_STOPPED_STATE_OUTPUT="exited\t137\tfalse",
                )
                unclean_initial_states.append((initial, completed, commands))
            created_record = (
                f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\tcreated"
            )
            never_started, never_started_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=created_record,
                FAKE_DOCKER_STOPPED_STATE_OUTPUT="created\t0\tfalse",
            )
            live_oneoff, live_oneoff_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=(
                    f"{oneoff_id}\tprovider\t{project}\t{root}\t{deployment}\tTrue\trunning"
                ),
                FAKE_DOCKER_STOPPED_STATE_OUTPUT="running\t0\tfalse",
            )
            settled_oneoff, settled_oneoff_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=(
                    f"{oneoff_id}\tprovider\t{project}\t{root}\t{deployment}\tTrue\texited"
                ),
            )
            down_failed, down_failed_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_DOWN_STATUS="9",
            )
            down_cancelled, down_cancelled_commands = run_down(
                FAKE_DOCKER_PS_OUTPUT=owned,
                FAKE_DOCKER_DOWN_STATUS="143",
            )
            irrelevant, irrelevant_commands = run_down(
                RUNNER_INPUT_ORIGIN="command line"
            )

            invalid_lock_deployment = "bad-lock"
            invalid_lock = (
                runtime_directory
                / f"magnet-deploy-provider-{invalid_lock_deployment}.lock"
            )
            os.mkfifo(invalid_lock)
            invalid_lock_result, invalid_lock_commands = run_down(
                DEPLOYMENT_INPUT=invalid_lock_deployment
            )
            malformed_cases = []
            for label, record in (
                ("malformed", "malformed"),
                (
                    "foreign checkout",
                    f"{provider_id}\tprovider\t{project}\t/other\t{deployment}\tFalse\trunning",
                ),
                (
                    "foreign deployment",
                    f"{provider_id}\tprovider\t{project}\t{root}\tother-a\tFalse\trunning",
                ),
                (
                    "missing oneoff fact",
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\t\trunning",
                ),
                (
                    "unknown state",
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse\tunknown",
                ),
            ):
                completed, commands = run_down(FAKE_DOCKER_PS_OUTPUT=record)
                malformed_cases.append((label, completed, commands))

        selection = (
            "ps -a --no-trunc "
            f"--filter label=com.docker.compose.project={project} --format "
            r'{{.ID}}\t{{.Label "com.docker.compose.service"}}\t'
            r'{{.Label "com.docker.compose.project"}}\t'
            r'{{.Label "com.docker.compose.project.working_dir"}}\t'
            r'{{.Label "io.magnet.deployment"}}\t'
            r'{{.Label "com.docker.compose.oneoff"}}\t{{.State}}'
        )
        compose_prefix = (
            f"compose -p {project} --project-directory {root} "
            f"-f {root}/compose/provider-teardown.yml"
        )
        stop = f"{compose_prefix} stop --timeout -1 provider"
        down = f"{compose_prefix} down --timeout 600 --remove-orphans"
        inspect_stop = (
            "inspect --format {{.State.Status}}\t{{.State.ExitCode}}\t"
            f"{{{{.State.OOMKilled}}}} {provider_id}"
        )
        inspect_second_stop = inspect_stop.replace(provider_id, duplicate_provider_id)
        self.assertEqual(two_running.returncode, 0, two_running.stderr)
        self.assertEqual(
            two_running_commands, [selection, stop, inspect_stop, inspect_second_stop, down]
        )
        self.assertNotEqual(second_provider_failed.returncode, 0)
        self.assertEqual(second_provider_failed.stdout, "")
        self.assertEqual(
            second_provider_failed_commands, [selection, stop, inspect_stop, inspect_second_stop]
        )
        self.assertIn("graceful drain was not proved", second_provider_failed.stderr)

        for completed, commands, expected in (
            (succeeded, succeeded_commands, [selection, stop, inspect_stop, inspect_second_stop, down]),
            (empty, empty_commands, [selection, stop, down]),
        ):
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(commands, expected)
            self.assertIn("No volume removal was requested", completed.stdout)

        self.assertEqual(inspection_failed.returncode, 7)
        self.assertEqual(inspection_failed.stdout, "")
        self.assertEqual(inspection_failed_commands, [selection])
        self.assertIn("No container was intentionally changed", inspection_failed.stderr)

        self.assertEqual(stop_failed.returncode, 8)
        self.assertEqual(stop_failed.stdout, "")
        self.assertEqual(stop_failed_commands, [selection, stop])
        self.assertIn("terminal-delivery state is uncertain", stop_failed.stderr)
        self.assertEqual(stop_cancelled.returncode, 130)
        self.assertEqual(stop_cancelled.stdout, "")
        self.assertEqual(stop_cancelled_commands, [selection, stop])
        self.assertIn("terminal-delivery state is uncertain", stop_cancelled.stderr)
        self.assertEqual(stop_timed_out.returncode, 124)
        self.assertEqual(stop_timed_out_commands, [selection, stop])
        self.assertEqual(stop_timed_out.stdout, "")
        self.assertIn("may still be draining", stop_timed_out.stderr)
        for label, completed, commands in unconfirmed_stops:
            with self.subTest(stop=label):
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertEqual(commands, [selection, stop, inspect_stop])
                self.assertIn("teardown", completed.stderr)
        self.assertEqual(stop_unreadable.returncode, 7)
        self.assertEqual(stop_unreadable_commands, [selection, stop, inspect_stop])
        self.assertEqual(stop_unreadable.stdout, "")
        for initial, completed, commands in unclean_initial_states:
            with self.subTest(initial=initial):
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(completed.stdout, "")
                self.assertEqual(commands, [selection, stop, inspect_stop])
                self.assertIn("graceful drain was not proved", completed.stderr)
        with self.subTest(initial="created"):
            self.assertEqual(never_started.returncode, 0, never_started.stderr)
            self.assertEqual(never_started_commands, [selection, stop, inspect_stop, down])
        with self.subTest(oneoff="running provider"):
            self.assertNotEqual(live_oneoff.returncode, 0)
            self.assertEqual(
                live_oneoff_commands, [selection, stop, inspect_stop.replace(provider_id, oneoff_id)]
            )
        with self.subTest(oneoff="settled provider"):
            self.assertEqual(settled_oneoff.returncode, 0, settled_oneoff.stderr)
            self.assertEqual(
                settled_oneoff_commands,
                [selection, stop, inspect_stop.replace(provider_id, oneoff_id), down],
            )

        self.assertEqual(down_failed.returncode, 9)
        self.assertEqual(down_failed.stdout, "")
        self.assertEqual(down_failed_commands, [selection, stop, inspect_stop, inspect_second_stop, down])
        self.assertIn("removal may be partial", down_failed.stderr)
        self.assertIn("did not request removal", down_failed.stderr)
        self.assertEqual(down_cancelled.returncode, 143)
        self.assertEqual(down_cancelled.stdout, "")
        self.assertEqual(down_cancelled_commands, [selection, stop, inspect_stop, inspect_second_stop, down])
        self.assertIn("removal may be partial", down_cancelled.stderr)
        self.assertIn("did not request removal", down_cancelled.stderr)

        self.assertEqual(irrelevant.returncode, 2)
        self.assertEqual(irrelevant.stdout, "")
        self.assertEqual(irrelevant_commands, [])
        self.assertIn("RUNNER is not an input", irrelevant.stderr)

        self.assertEqual(invalid_lock_result.returncode, 2)
        self.assertEqual(invalid_lock_result.stdout, "")
        self.assertEqual(invalid_lock_commands, [])
        self.assertIn("mode-0600 runtime operation lock", invalid_lock_result.stderr)

        for label, completed, commands in malformed_cases:
            with self.subTest(label=label):
                self.assertEqual(completed.returncode, 2)
                self.assertEqual(completed.stdout, "")
                self.assertEqual(commands, [selection])
                self.assertIn("foreign or malformed", completed.stderr)
                self.assertIn("No container was intentionally changed", completed.stderr)

    def test_docker_context_is_deny_by_default(self) -> None:
        lines = _policy_lines_from_text(
            (REVIEWED_ROOT / ".dockerignore").read_text(encoding="utf-8")
        )
        self.assertEqual(lines[0], "*")
        admissions = [line for line in lines if line.startswith("!")]
        allowed_roots = {
            ".dockerignore",
            ".wheelhouse",
            "wheelhouse-tool-release.json",
            "Makefile",
            "compose",
            "config",
            "containers",
            "contracts",
            "bootstrap",
            "dependencies",
            "magnet_provider",
            "models",
            "products",
            "pyproject.toml",
            "repository_checks",
            "requirements.lock",
            "requirements.provider-tools-source.json",
            "scripts",
            "tests",
        }
        for admission in admissions:
            with self.subTest(admission=admission):
                self.assertIn(admission[1:].split("/", 1)[0], allowed_roots)

        # Recursive admission is exceptional. Exact leaves may evolve with a
        # real Dockerfile consumer without creating a third inventory here.
        self.assertEqual(
            {line for line in admissions if "**" in line},
            {
                "!bootstrap/acquisition/**",
                "!contracts/upstream/nmr_api_v1/**/*.json",
                "!magnet_provider/**",
                "!repository_checks/**",
                "!tests/**",
            },
        )
        self.assertNotIn("!models/**", admissions)
        for required_exclusion in (
            "contracts/*",
            "contracts/vectors/*",
            "contracts/upstream/*",
            "compose/*",
            "config/*",
            "containers/*",
            "containers/test/*",
            "containers/lock/*",
            "containers/runner-lock/*",
            "scripts/*",
            "models/*/*",
            "models/*/runner/*",
            "models/*/runner/targets/*/*",
        ):
            self.assertIn(required_exclusion, lines)

    def test_test_image_has_one_pinned_networked_base(self) -> None:
        dockerfile = (
            REVIEWED_ROOT / "containers/test/Dockerfile"
        ).read_text(encoding="utf-8")
        self.assertIn("ARG TEST_BASE_IMAGE", dockerfile)
        self.assertIn("FROM ${TEST_BASE_IMAGE}", dockerfile)
        self.assertNotIn("pip install --require-hashes", dockerfile)
        self.assertNotIn("@sha256:", dockerfile)

        base_dockerfile = (
            REVIEWED_ROOT / "containers/test/Dockerfile.base"
        ).read_text(encoding="utf-8")
        first_line = base_dockerfile.splitlines()[0]
        self.assertIn("docker/dockerfile:1.7@sha256:", first_line)
        external_bases = [
            line
            for line in base_dockerfile.splitlines()
            if line.startswith("FROM ") and not line.startswith(("FROM scratch ", "FROM installer "))
        ]
        self.assertEqual(len(external_bases), 1)
        self.assertIn("@sha256:", external_bases[0])
        self.assertTrue(external_bases[0].endswith(" AS installer"))
        self.assertIn("FROM installer AS python_test_base", base_dockerfile)
        for option in ("--network=none", "--no-index", "--find-links", "--require-hashes", "dependencies/provider-core-api.lock", "requirements.lock"):
            with self.subTest(option=option):
                self.assertIn(option, base_dockerfile)
        self.assertIn("USER 65532:65532", dockerfile)
        self.assertEqual(
            [
                line
                for line in dockerfile.splitlines()
                if line.startswith("ENTRYPOINT ")
            ],
            [
                'ENTRYPOINT ["python", "-P", '
                '"/test-suites/repository/run_unittest.py"]'
            ],
        )

        lock_dockerfile = (
            REVIEWED_ROOT / "containers/lock/Dockerfile"
        ).read_text(encoding="utf-8")
        from_lines = [
            line for line in lock_dockerfile.splitlines() if line.startswith("FROM ")
        ]
        self.assertEqual(len(from_lines), 2)
        self.assertTrue(all("@sha256:" in line for line in from_lines))

        lock_context = (
            REVIEWED_ROOT / "containers/lock/Dockerfile.dockerignore"
        ).read_text(encoding="utf-8")
        self.assertIn("*", _policy_lines_from_text(lock_context))
        self.assertNotIn("!magnet_provider/", lock_context)
        self.assertNotIn("!tests/", lock_context)

    def test_production_services_restart_unless_stopped(self) -> None:
        production_compose = [REVIEWED_ROOT / "compose/provider.yml"]
        production_compose.extend(
            sorted((REVIEWED_ROOT / "models").glob("*/runner/serve.compose.yml"))
        )
        self.assertGreater(len(production_compose), 1)
        for path in production_compose:
            with self.subTest(path=path):
                compose = path.read_text(encoding="utf-8")
                self.assertIn("restart: unless-stopped", compose)
                self.assertNotIn('restart: "no"', compose)
                self.assertNotIn("restart: always", compose)

        provider_check = (REVIEWED_ROOT / "compose/provider-check.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('  provider:\n    restart: "no"', provider_check)
        product_check = REVIEWED_ROOT / (
            "products/default/provider/proof/provider-check.compose.yml"
        )
        product_check_text = product_check.read_text(encoding="utf-8")
        self.assertNotRegex(
            product_check_text,
            r"(?m)^  runner-[a-z0-9_]+:\s*$",
        )
        for path in sorted(
            (REVIEWED_ROOT / "models").glob(
                "*/runner/serve-check.compose.yml"
            )
        ):
            with self.subTest(path=path):
                self.assertIn(
                    'restart: "no"',
                    path.read_text(encoding="utf-8"),
                )

    def test_provider_container_keeps_a_narrow_security_boundary(self) -> None:
        secret_access = (
            REVIEWED_ROOT / "scripts/provider-secret-access.sh"
        ).read_text(encoding="utf-8")
        uid_match = re.search(
            r"^readonly provider_secret_uid=([1-9][0-9]*)$",
            secret_access,
            re.MULTILINE,
        )
        self.assertIsNotNone(uid_match)
        provider_uid = uid_match.group(1)

        dockerfile = (
            REVIEWED_ROOT / "containers/provider/Dockerfile"
        ).read_text(encoding="utf-8")
        from_lines = [
            line for line in dockerfile.splitlines() if line.startswith("FROM ")
        ]
        self.assertEqual(len(from_lines), 3)
        self.assertEqual(from_lines[0], "FROM scratch AS wheelhouse")
        self.assertIn("@sha256:", from_lines[1])
        self.assertTrue(from_lines[1].endswith(" AS installer"))
        self.assertEqual(from_lines[2], "FROM installer AS provider")
        self.assertIn("--mount=type=bind,from=wheelhouse,source=/wheels", dockerfile)
        self.assertIn("COPY source/ /build/", dockerfile)
        self.assertNotIn("COPY . /build", dockerfile)
        self.assertIn("--require-hashes --only-binary=:all:", dockerfile)
        self.assertIn(f"USER {provider_uid}:{provider_uid}", dockerfile)
        self.assertNotIn("requirements.lock /tmp", dockerfile)
        self.assertIn('ENTRYPOINT ["magnet-provider-product"]', dockerfile)
        self.assertNotIn("magnet_provider_products.default", dockerfile)

        compose = (
            REVIEWED_ROOT / "compose/provider.yml"
        ).read_text(encoding="utf-8")
        product = tomllib.loads(
            (
                REVIEWED_ROOT
                / "products/default/provider-deployment.toml"
            ).read_text(encoding="utf-8")
        )
        implementation_compose = "".join(
            (
                REVIEWED_ROOT / Path(manifest).parent / "provider.compose.yml"
            ).read_text(encoding="utf-8")
            for manifest in product["implementation_manifests"]
        )
        product_compose = compose + implementation_compose
        self.assertIn("- magnet-provider-product", compose)
        self.assertNotIn("magnet_provider_products.default", compose)
        for required in (
            f'user: "{provider_uid}:{provider_uid}"',
            "read_only: true",
            "- no-new-privileges:true",
            "pids_limit: 64",
            "mem_limit: 256m",
            "memswap_limit: 256m",
            "/run/magnet-provider:size=64k,mode=0700,noexec,nosuid,nodev",
            "source: provider-lifetime",
            "target: /run/magnet-provider-lifetime",
            "nocopy: true",
            "type: tmpfs",
            "device: tmpfs",
            f"size=64k,uid={provider_uid},gid={provider_uid},mode=0700,noexec,nosuid,nodev",
            'io.magnet.deployment: "${PROVIDER_DEPLOYMENT:?set PROVIDER_DEPLOYMENT through make}"',
            f"uid={provider_uid},gid={provider_uid}",
            "/run/config/magnet-provider/provider.toml",
            "/run/secrets/magnet-provider/provider.signing.private.json",
            "PROVIDER_STOP_GRACE_SECONDS",
            "PROVIDER_STARTUP_WAIT_SECONDS",
        ):
            with self.subTest(required=required):
                self.assertIn(required, product_compose)
        for forbidden in (
            "privileged:",
            "network_mode: host",
            "/var/run/docker.sock",
            "restart: always",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, product_compose)

        check_compose = (
            REVIEWED_ROOT / "compose/provider-check.yml"
        ).read_text(encoding="utf-8")
        for required in (
            "internal: true",
            f'user: "{provider_uid}:{provider_uid}"',
            f"uid={provider_uid},gid={provider_uid}",
            "PROVIDER_CHECK_SERVER_A_CA_CERTIFICATE",
            "PROVIDER_CHECK_PEER_DIRECTORY",
        ):
            self.assertIn(required, check_compose)
        for forbidden in (
            "/var/run/docker.sock",
            "/site-packages/",
        ):
            self.assertNotIn(forbidden, check_compose)

        self.assertEqual(compose.count("${PROVIDER_STOP_GRACE_SECONDS:"), 1)
        self.assertEqual(
            compose.count("${PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS:"),
            1,
        )

    def test_lock_renderer_has_one_narrow_networked_boundary(self) -> None:
        lock_compose = (
            REVIEWED_ROOT / "compose/lock.yml"
        ).read_text(encoding="utf-8")
        for required in (
            '${LOCK_UID:?set LOCK_UID}:${LOCK_GID:?set LOCK_GID}',
            "read_only: true",
            "- ALL",
            "- no-new-privileges:true",
            "${DEPENDENCY_LOCK_REQUIREMENTS:?set DEPENDENCY_LOCK_REQUIREMENTS}:/work/requirements.in:ro",
            "--generate-hashes",
            "platform: linux/amd64",
            '${DEPENDENCY_LOCK_CONSTRAINTS:?set DEPENDENCY_LOCK_CONSTRAINTS}:/work/dependencies/provider-core-api.lock:ro',
            '"3.12"',
            "--only-binary",
            "--no-python-downloads",
        ):
            with self.subTest(required=required):
                self.assertIn(required, lock_compose)
        for forbidden in ("../magnet_provider", "/var/run/docker.sock", "privileged:"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, lock_compose)

        runner_lock_compose = (
            REVIEWED_ROOT / "compose/runner-lock.yml"
        ).read_text(encoding="utf-8")
        for required in (
            '${RUNNER_LOCK_DOCKERFILE:?set RUNNER_LOCK_DOCKERFILE}',
            '${LOCK_UID:?set LOCK_UID}:${LOCK_GID:?set LOCK_GID}',
            "read_only: true",
            "- ALL",
            "- no-new-privileges:true",
            '${RUNNER_LOCK_INTENT:?set RUNNER_LOCK_INTENT}:/work/pyproject.toml:ro',
            '${RUNNER_LOCK_SEED:?set RUNNER_LOCK_SEED}:/seed/requirements.lock:ro',
            "/out:size=40m,mode=1777,noexec,nosuid,nodev",
            "--generate-hashes",
        ):
            with self.subTest(required=required):
                self.assertIn(required, runner_lock_compose)
        for forbidden in (
            "/var/run/docker.sock",
            "privileged:",
            "../models",
            "device_requests:",
            "RUNNER_LOCK_OUTPUT",
            "RUNNER_LOCK_CONSTRAINTS",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, runner_lock_compose)


def _copy_default_product_deployment(root: Path) -> None:
    product_deployment = "products/default/provider-deployment.toml"
    product = tomllib.loads(
        (REVIEWED_ROOT / product_deployment).read_text(encoding="utf-8")
    )
    sources = (
        "products/default/deployment.toml.example",
        product_deployment,
        *product["implementation_manifests"],
        "scripts/provider-implementation-manifest.py",
        "scripts/toml-to-bash.py",
        "scripts/provider-product-admission.sh",
    )
    for relative in sources:
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REVIEWED_ROOT / relative, destination)


def _copy_named_targets(root: Path, deployment: str, product: str = "default") -> None:
    """Retain product ownership even when the provider config marker is lost."""
    destination = root / "config/deployments" / deployment / "deployment.toml"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REVIEWED_ROOT / "products" / product / "deployment.toml.example", destination)


def _select_two_implementation_product(root: Path) -> None:
    fixture = Path(__file__).parent / "fixtures/image-build-inputs"
    shutil.copy2(
        fixture / "provider-deployment-two-implementations.toml",
        root / "products/default/provider-deployment.toml",
    )
    destination = root / "models/other/provider/deployment.toml"
    destination.parent.mkdir(parents=True)
    shutil.copy2(fixture / "implementation-deployment-other.toml", destination)


def _select_mixed_product(root: Path) -> None:
    fixture = Path(__file__).parent / "fixtures/provider-products"
    shutil.copy2(
        fixture / "mixed.toml",
        root / "products/default/provider-deployment.toml",
    )
    _copy_embedded_fixture_contribution(root)


def _select_runnerless_product(root: Path) -> None:
    fixture = Path(__file__).parent / "fixtures/provider-products"
    shutil.copy2(
        fixture / "runnerless.toml",
        root / "products/default/provider-deployment.toml",
    )
    declaration = root / "products/default/provider-deployment.toml"
    declaration.write_text(declaration.read_text().replace('"runnerless_fixture"', '"default"'))
    _copy_embedded_fixture_contribution(root)


def _copy_embedded_fixture_contribution(root: Path) -> None:
    shutil.copytree(
        REVIEWED_ROOT / "models/embedded_fixture",
        root / "models/embedded_fixture",
        dirs_exist_ok=True,
    )


def _policy_lines_from_text(value: str) -> list[str]:
    return [
        line.strip()
        for line in value.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class _Mount:
    def __init__(
        self,
        *,
        mount_options: frozenset[str],
        fs_type: str,
        super_options: frozenset[str],
    ) -> None:
        self.mount_options = mount_options
        self.fs_type = fs_type
        self.all_options = mount_options | super_options


def _mount_for(mount_point: str) -> _Mount:
    # mountinfo separates VFS mount flags from filesystem superblock flags;
    # security posture may be enforced by either side, so retain both.
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            raise AssertionError("invalid /proc/self/mountinfo row")
        fields = before.split()
        if fields[4] != mount_point:
            continue
        after_fields = after.split()
        return _Mount(
            mount_options=frozenset(fields[5].split(",")),
            fs_type=after_fields[0],
            super_options=frozenset(after_fields[2].split(",")),
        )
    raise AssertionError(f"missing mount point: {mount_point}")


if __name__ == "__main__":
    unittest.main()
