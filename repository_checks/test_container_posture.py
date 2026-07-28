"""Prove reviewed container authority and host-side composition declarations."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


REVIEWED_ROOT = Path("/reviewed-root")


class RuntimePostureTests(unittest.TestCase):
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
        self.assertEqual((cgroup / "memory.max").read_text().strip(), "134217728")
        self.assertEqual((cgroup / "memory.swap.max").read_text().strip(), "0")
        self.assertEqual((cgroup / "cpu.max").read_text().strip(), "50000 100000")


class ReviewedSourcePostureTests(unittest.TestCase):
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
            "FAKE_DOCKER_RUNNER_CONTRACT_ID": "magnet.e01.runner.v1",
            "FAKE_DOCKER_RUNNER_TARGET": "cuda13-x86_64",
        }

        result = subprocess.run(
            [
                str(resolver),
                "runner",
                reference,
                input_id,
                "e_01_jvae_nmrexp",
                "magnet.e01.runner.v1",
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
             "e_01_jvae_nmrexp", "magnet.e01.runner.v1", "cpu-x86_64"],
            env=environment | {"FAKE_DOCKER_RUNNER_TARGET": "cpu-x86_64|"},
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(forged.returncode, 2)
        self.assertIn("malformed image metadata", forged.stderr)

    def test_localhost_trust_requires_the_explicit_operator_lane(self) -> None:
        script = REVIEWED_ROOT / "scripts/provider-deployment.sh"
        base_environment = os.environ.copy() | {
            "DEPLOYMENT_INPUT": "test-deployment",
            "DEPLOYMENT_INPUT_ORIGIN": "command line",
        }
        for name in (
            "LOCALHOST_CA_CERTIFICATE_INPUT",
            "LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN",
        ):
            base_environment.pop(name, None)
        cases = (
            (
                {"PROVIDER_LOCALHOST": "1"},
                "LOCALHOST_CA_CERTIFICATE must be set on the make command line",
            ),
            (
                {
                    "PROVIDER_LOCALHOST": "0",
                    "LOCALHOST_CA_CERTIFICATE_INPUT": "/tmp/ca.crt",
                    "LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN": "command line",
                },
                "LOCALHOST_CA_CERTIFICATE is accepted only by "
                "provider/deployment/config/localhost or "
                "provider/deployment/up/localhost",
            ),
        )
        for additions, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic):
                result = subprocess.run(
                    ["bash", str(script), "config"],
                    env=base_environment | additions,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn(diagnostic, result.stderr)

    def test_root_secret_preparation_requires_a_root_owned_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            config = root / "config/deployments/test"
            secrets = root / "secrets/deployments/test/openai-chat-completions.d"
            scripts.mkdir(parents=True)
            config.mkdir(parents=True)
            secrets.mkdir(parents=True)
            shutil.copy2(
                REVIEWED_ROOT / "scripts/provider-secrets.sh",
                scripts / "provider-secrets.sh",
            )
            shutil.copy2(
                REVIEWED_ROOT / "scripts/operator-input.sh",
                scripts / "operator-input.sh",
            )
            shutil.copy2(
                REVIEWED_ROOT / "scripts/provider-secret-access.sh",
                scripts / "provider-secret-access.sh",
            )
            (config / "provider.toml").write_text("config\n", encoding="ascii")
            (secrets / "10-live.toml").write_text("live\n", encoding="ascii")

            completed = subprocess.run(
                [
                    "/bin/bash",
                    "-c",
                    "id() { if [[ $1 == -u ]]; then printf '0\\n'; "
                    "else command /usr/bin/id \"$@\"; fi; }; "
                    "export -f id; exec /bin/bash \"$1\"",
                    "provider-secrets-test",
                    scripts / "provider-secrets.sh",
                ],
                cwd=root,
                env={
                    "PATH": "/usr/bin:/bin",
                    "DEPLOYMENT_INPUT": "test",
                    "DEPLOYMENT_INPUT_ORIGIN": "command line",
                },
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(completed.returncode, 2)
        self.assertIn("root-owned checkout path", completed.stderr)
        self.assertNotIn("Type prepare", completed.stdout)

    def test_named_deployment_inventory_is_atomic_and_docker_free(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            deployments = root / "config/deployments"
            tools = root / "tools"
            scripts.mkdir(parents=True)
            deployments.mkdir(parents=True)
            tools.mkdir()
            for name in ("operator-input.sh", "provider-deployment.sh"):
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
            for name in ("operator-input.sh", "provider-deployment.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)
            product = root / "products/default/provider-deployment.toml"
            product.write_text(
                product.read_text().replace(
                    "]\n",
                    '  "models/other/provider/deployment.toml",\n]\n',
                ),
                encoding="ascii",
            )
            product_text = product.read_text(encoding="ascii")
            target_example = root / "products/default/deployment.toml.example"
            shutil.copy2(
                Path(__file__).parent
                / "fixtures/two-capability-deployment-targets.toml",
                target_example,
            )
            config = root / "config"
            config.mkdir()
            (config / "provider.toml.example").write_text(
                "provider config\n", encoding="ascii"
            )
            e01_template = root / "models/e_01_jvae_nmrexp/provider"
            e01_template.mkdir(parents=True, exist_ok=True)
            (e01_template / "e01.toml.example").write_text(
                "E01 config\n", encoding="ascii"
            )
            other_template = root / "models/other/provider"
            other_template.mkdir(parents=True)
            marker_name = f"PWNED_{Path(temporary_directory).name}"
            other_input_name = (
                f"other $(touch {marker_name}) `echo` 'quoted' *"
            )
            other_manifest = other_template / "deployment.toml"
            other_manifest_text = (
                'schema_id = "magnet.provider.deployment.capability.v1"\n'
                'capability_key = "other"\n'
                'runner_ref = "other_runner"\n'
                'runner_service = "runner-other"\n'
                'runner_volume = "runner-session-other"\n'
                'runner_image_environment = "OTHER_RUNNER_IMAGE_REF"\n'
                'gpu_device_environment = "OTHER_GPU_DEVICE"\n'
                'binding_config_environment = "OTHER_CONFIG_PATH"\n'
                f'secret_input_path = "{other_input_name}"\n'
                f'secret_example_template = '
                f'"secrets/{other_input_name}/20-local.toml.example"\n'
                'secret_input_environment = "OTHER_INPUT_PATH"\n'
            )
            other_manifest.write_text(other_manifest_text, encoding="ascii")
            (other_template / "other.toml.example").write_text(
                "other config\n", encoding="ascii"
            )
            endpoint = root / "secrets/openai-chat-completions.d"
            endpoint.mkdir(parents=True)
            (endpoint / "10-remote.toml.example").write_text(
                "endpoint config\n", encoding="ascii"
            )
            other_input = root / "secrets" / other_input_name
            other_input.mkdir()
            (other_input / "20-local.toml.example").write_text(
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
            e01_config = config / "deployments/local-a/capabilities/e01.toml"
            other_config = config / "deployments/local-a/capabilities/other.toml"
            installed_example = (
                root
                / "secrets/deployments/local-a/openai-chat-completions.d"
                / "10-remote.toml.example"
            )
            installed_other_example = (
                root
                / "secrets/deployments/local-a"
                / other_input_name
                / "20-local.toml.example"
            )

            product.write_text(
                product_text.replace("product.v1", "product.unknown"),
                encoding="ascii",
            )
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(provider_config.exists())
            product.write_text(product_text, encoding="ascii")

            other_manifest.write_text(other_manifest_text + "unused = 1\n")
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(provider_config.exists())
            other_manifest.write_text(other_manifest_text, encoding="ascii")

            other_config.mkdir(parents=True)
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertFalse(provider_config.exists())
            self.assertFalse(e01_config.exists())
            other_config.rmdir()

            collision = other_manifest_text.replace(
                f'secret_input_path = "{other_input_name}"',
                'secret_input_path = "openai-chat-completions.d"',
            ).replace(
                f'secrets/{other_input_name}/20-local.toml.example',
                'secrets/openai-chat-completions.d/10-remote.toml.example',
            )
            other_manifest.write_text(collision, encoding="ascii")
            rejected = initialize()
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("share one input example", rejected.stderr)
            self.assertFalse(provider_config.exists())
            other_manifest.write_text(other_manifest_text, encoding="ascii")

            first = initialize()
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(provider_config.read_text(), "provider config\n")
            self.assertEqual(deployment_targets.read_text(), target_example.read_text())
            self.assertEqual(provider_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(e01_config.read_text(), "E01 config\n")
            self.assertEqual(e01_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(installed_example.read_text(), "endpoint config\n")
            self.assertEqual(installed_example.stat().st_mode & 0o777, 0o600)
            self.assertEqual(other_config.read_text(), "other config\n")
            self.assertEqual(installed_other_example.read_text(), "other input\n")
            self.assertFalse((Path.cwd() / marker_name).exists())

            provider_config.write_text("operator config\n", encoding="ascii")
            provider_config.chmod(0o664)
            provider_config_inode = provider_config.stat().st_ino
            deployment_targets.write_text("operator targets\n", encoding="ascii")
            deployment_targets.chmod(0o664)
            deployment_targets_inode = deployment_targets.stat().st_ino
            e01_config.write_text("operator E01 config\n", encoding="ascii")
            e01_config.chmod(0o664)
            e01_config_inode = e01_config.stat().st_ino
            (endpoint / "10-remote.toml.example").write_text(
                "updated endpoint config\n", encoding="ascii"
            )
            (other_input / "20-local.toml.example").write_text(
                "updated other input\n", encoding="ascii"
            )
            second = initialize()
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(provider_config.read_text(), "operator config\n")
            self.assertEqual(provider_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(provider_config.stat().st_ino, provider_config_inode)
            self.assertEqual(deployment_targets.read_text(), "operator targets\n")
            self.assertEqual(deployment_targets.stat().st_mode & 0o777, 0o644)
            self.assertEqual(
                deployment_targets.stat().st_ino, deployment_targets_inode
            )
            self.assertEqual(e01_config.read_text(), "operator E01 config\n")
            self.assertEqual(e01_config.stat().st_mode & 0o777, 0o644)
            self.assertEqual(e01_config.stat().st_ino, e01_config_inode)
            self.assertEqual(
                installed_example.read_text(),
                "updated endpoint config\n",
            )
            self.assertEqual(installed_example.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                installed_other_example.read_text(), "updated other input\n"
            )
            provider_state = file_state(provider_config)
            deployment_targets_state = file_state(deployment_targets)
            e01_state = file_state(e01_config)
            example_state = file_state(installed_example)
            other_state = file_state(other_config)
            other_example_state = file_state(installed_other_example)
            third = initialize()

            self.assertEqual(third.returncode, 0, third.stderr)
            self.assertEqual(file_state(provider_config), provider_state)
            self.assertEqual(
                file_state(deployment_targets), deployment_targets_state
            )
            self.assertEqual(file_state(e01_config), e01_state)
            self.assertEqual(file_state(installed_example), example_state)
            self.assertEqual(file_state(other_config), other_state)
            self.assertEqual(file_state(installed_other_example), other_example_state)

    def test_named_deployment_status_is_atomic_and_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in ("operator-input.sh", "provider-deployment.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)

            deployment = "orphan-a"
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
                        "target=cpu-x86_64",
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
                        f"exec {provider_id} python -P -m "
                        "magnet_provider_products.default status",
                    )

            valid = status(
                FAKE_DOCKER_PS_OUTPUT="\n".join(rows),
                FAKE_DOCKER_VOLUME_OUTPUT=(
                    f"magnet-deploy-provider-{deployment}_provider-state\t"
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
                    f"magnet-deploy-provider-{deployment}_provider-state\t"
                    f"{project}\t{deployment}"
                ),
                FAKE_DOCKER_EXEC_OUTPUT="ready\nstopping\n",
            )
            bad_lifecycle_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            failed = status(FAKE_DOCKER_PS_STATUS="7")
            failed_commands = docker_log.read_text().splitlines()
            docker_log.unlink()
            _select_two_capability_product(root)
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

        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(
            valid.stdout,
            "\n".join(rows)
            + "\nprovider lifecycle note: 1 Compose one-off container record(s) "
            "shown above; excluded from durable service state\n"
            f"volume=magnet-deploy-provider-{deployment}_provider-state\t"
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

    def test_named_deployment_logs_follow_one_owned_container(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in ("operator-input.sh", "provider-deployment.sh"):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            _copy_default_product_deployment(root)

            deployment = "orphan-a"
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
                CAPABILITY_INPUT="e01",
                CAPABILITY_INPUT_ORIGIN="command line",
                FAKE_DOCKER_PS_OUTPUT=f"{runner_id}\t{root}",
                FAKE_DOCKER_LOGS_OUTPUT="runner line\n",
            )
            missing_capability, missing_capability_commands = run_logs(
                "runner-logs",
            )
            unknown_capability, unknown_capability_commands = run_logs(
                "runner-logs",
                CAPABILITY_INPUT="unknown",
                CAPABILITY_INPUT_ORIGIN="command line",
            )
            _select_two_capability_product(root)
            other_runner, other_runner_commands = run_logs(
                "runner-logs",
                CAPABILITY_INPUT="other",
                CAPABILITY_INPUT_ORIGIN="command line",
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
                CAPABILITY_INPUT="e01",
                CAPABILITY_INPUT_ORIGIN="command line",
                FAKE_DOCKER_PS_OUTPUT=(
                    f"{runner_id}\t{root}\n{candidate_id}\t{root}"
                ),
            )
            runner_missing, runner_missing_commands = run_logs(
                "runner-logs",
                CAPABILITY_INPUT="e01",
                CAPABILITY_INPUT_ORIGIN="command line",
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
                "LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN",
                "CAPABILITY_INPUT_ORIGIN",
            ):
                completed, commands = run_logs(
                    "provider-logs",
                    **{origin: "command line"},
                )
                unused_cases.append((origin, completed, commands))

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

        self.assertEqual(missing_capability.returncode, 2)
        self.assertIn("CAPABILITY must be set", missing_capability.stderr)
        self.assertIn("CAPABILITY=e01", missing_capability.stderr)
        assert_not_followed(missing_capability)
        self.assertEqual(missing_capability_commands, [])

        self.assertEqual(unknown_capability.returncode, 2)
        self.assertIn("CAPABILITY must select", unknown_capability.stderr)
        assert_not_followed(unknown_capability)
        self.assertEqual(unknown_capability_commands, [])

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
            "make runner/logs DEPLOYMENT=other-a CAPABILITY=e01",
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
            for name in ("operator-input.sh", "provider-deployment.sh"):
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
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse",
                    f"{runner_id}\trunner\t{project}\t{root}\t{deployment}\tFalse",
                    f"{oneoff_id}\tretired-check\t{project}\t{root}\t{deployment}\tTrue",
                    f"{duplicate_provider_id}\tprovider\t{project}\t{root}\t{deployment}\tFalse",
                )
            )
            succeeded, succeeded_commands = run_down(FAKE_DOCKER_PS_OUTPUT=owned)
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
                    f"{provider_id}\tprovider\t{project}\t/other\t{deployment}\tFalse",
                ),
                (
                    "foreign deployment",
                    f"{provider_id}\tprovider\t{project}\t{root}\tother-a\tFalse",
                ),
                (
                    "missing oneoff fact",
                    f"{provider_id}\tprovider\t{project}\t{root}\t{deployment}\t",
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
            '{{.Label "com.docker.compose.oneoff"}}'
        )
        compose_prefix = (
            f"compose -p {project} --project-directory {root} "
            f"-f {root}/compose/provider-teardown.yml"
        )
        stop = f"{compose_prefix} stop --timeout 600 provider"
        down = f"{compose_prefix} down --timeout 600 --remove-orphans"

        for completed, commands in (
            (succeeded, succeeded_commands),
            (empty, empty_commands),
        ):
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(commands, [selection, stop, down])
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

        self.assertEqual(down_failed.returncode, 9)
        self.assertEqual(down_failed.stdout, "")
        self.assertEqual(down_failed_commands, [selection, stop, down])
        self.assertIn("removal may be partial", down_failed.stderr)
        self.assertIn("did not request removal", down_failed.stderr)
        self.assertEqual(down_cancelled.returncode, 143)
        self.assertEqual(down_cancelled.stdout, "")
        self.assertEqual(down_cancelled_commands, [selection, stop, down])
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
        lines = _policy_lines(REVIEWED_ROOT / ".dockerignore")
        self.assertEqual(lines[0], "*")
        admissions = [line for line in lines if line.startswith("!")]
        allowed_roots = {
            ".dockerignore",
            "Makefile",
            "compose",
            "config",
            "containers",
            "contracts",
            "magnet_provider",
            "models",
            "products",
            "pyproject.toml",
            "repository_checks",
            "requirements.lock",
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

    def test_compose_declares_the_runtime_security_boundary(self) -> None:
        compose = (REVIEWED_ROOT / "compose/test.yml").read_text(encoding="utf-8")
        for required in (
            'user: "65532:65532"',
            'network: none',
            'network_mode: "none"',
            'pull_policy: never',
            '${TEST_BASE_IMAGE:?set TEST_BASE_IMAGE}',
            "read_only: true",
            "cap_drop:",
            "- ALL",
            "- no-new-privileges:true",
            "pids_limit: 64",
            'cpus: "0.5"',
            "mem_limit: 128m",
            "memswap_limit: 128m",
            "/tmp:size=32m,mode=1777,noexec,nosuid,nodev",
        ):
            with self.subTest(required=required):
                self.assertIn(required, compose)
        for forbidden in ("privileged:", "network_mode: host", "/var/run/docker.sock"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, compose)
        command_block = compose.split("\n    command:\n", 1)[1]
        command_lines = command_block.split("\n    ", 1)[0].splitlines()
        self.assertEqual(command_lines, ["      - /test-suites/unit"])
        self.assertNotIn("run_unittest.py", compose)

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
        from_line = next(
            line
            for line in base_dockerfile.splitlines()
            if line.startswith("FROM ")
        )
        self.assertIn("@sha256:", from_line)
        self.assertIn("pip install --require-hashes", base_dockerfile)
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
        e01_check = REVIEWED_ROOT / (
            "models/e_01_jvae_nmrexp/provider/provider-check.compose.yml"
        )
        e01_check_text = e01_check.read_text(encoding="utf-8")
        self.assertIn("  runner-e01:\n", e01_check_text)
        self.assertIn('    restart: "no"', e01_check_text)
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

    def test_provider_image_and_compose_keep_the_process_boundary_narrow(self) -> None:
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
        self.assertEqual(len(from_lines), 1)
        self.assertIn("@sha256:", from_lines[0])
        self.assertIn("--require-hashes --only-binary=:all:", dockerfile)
        self.assertIn(f"USER {provider_uid}:{provider_uid}", dockerfile)
        self.assertIn("magnet_provider_products.default", dockerfile)
        self.assertNotIn("magnet_provider.provider_process", dockerfile)
        self.assertIn('ARG IMAGE_INPUT_ID', dockerfile)
        self.assertIn('io.magnet.image.input-id="$IMAGE_INPUT_ID"', dockerfile)
        self.assertIn('ARG PROVIDER_CONTRACT_INVENTORY', dockerfile)
        self.assertIn(
            'provider_contract_inventory(PRODUCT)', dockerfile
        )
        self.assertIn(
            'io.magnet.provider.contract-inventory.v1=', dockerfile
        )
        self.assertIn(
            f"install -d -o {provider_uid} -g {provider_uid} -m 0700 "
            "/var/lib/magnet-provider",
            dockerfile,
        )
        self.assertNotIn("requirements.lock /tmp", dockerfile)

        compose = (
            REVIEWED_ROOT / "compose/provider.yml"
        ).read_text(encoding="utf-8")
        e01_compose = (
            REVIEWED_ROOT
            / "models/e_01_jvae_nmrexp/provider/provider.compose.yml"
        ).read_text(encoding="utf-8")
        product_compose = compose + e01_compose
        for required in (
            f'user: "{provider_uid}:{provider_uid}"',
            "read_only: true",
            "- no-new-privileges:true",
            "pids_limit: 64",
            "mem_limit: 256m",
            "memswap_limit: 256m",
            "condition: service_started",
            "runner-session-e01:/run/magnet/capabilities/e01",
            "provider-state:/var/lib/magnet-provider",
            "/run/magnet-provider:size=64k,mode=0700,noexec,nosuid,nodev",
            f"uid={provider_uid},gid={provider_uid}",
            "/run/config/magnet-provider/provider.toml",
            "/run/secrets/magnet-provider/provider.signing.private.json",
            "/run/secrets/magnet-provider/openai-chat-completions.d",
            "magnet_provider_products.default",
            "PROVIDER_STOP_GRACE_SECONDS",
            "PROVIDER_STARTUP_WAIT_SECONDS",
        ):
            with self.subTest(required=required):
                self.assertIn(required, product_compose)
        self.assertNotIn("magnet_provider.provider_process", product_compose)
        for forbidden in (
            "privileged:",
            "network_mode: host",
            "/var/run/docker.sock",
            "restart: always",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, product_compose)

        localhost_compose = (
            REVIEWED_ROOT / "compose/provider-localhost.yml"
        ).read_text(encoding="utf-8")
        for required in (
            '"nmr.localhost:host-gateway"',
            "LOCALHOST_CA_CERTIFICATE_PATH",
            "/run/config/magnet-provider/server-a-ca.crt",
            "read_only: true",
        ):
            self.assertIn(required, localhost_compose)
        for forbidden in (
            "network_mode: host",
            "nmr_api_edge_dev_local",
            "/var/run/docker.sock",
            "privileged:",
        ):
            self.assertNotIn(forbidden, localhost_compose)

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

        runtime = (
            REVIEWED_ROOT / "scripts/provider-deployment.sh"
        ).read_text(encoding="utf-8")
        self.assertIn('readonly provider_compose="$repo_root/compose/provider.yml"', runtime)
        self.assertIn(
            'provider_product_deployment="$repo_root/products/default/'
            'provider-deployment.toml"',
            runtime,
        )
        self.assertIn(
            "readonly deployment_project_prefix=magnet-deploy-provider",
            runtime,
        )
        self.assertIn('runtime_directory=/run/magnet-deploy', runtime)
        for required in (
            'readonly provider_startup_wait_seconds=120',
            'com.docker.compose.project.working_dir',
            '--project-directory "$repo_root"',
            'up) run_deployment_up ;;',
        ):
            self.assertIn(required, runtime)
        provider_proof = runtime.split("\nrun_provider_check() (\n", 1)[1].split(
            "\n)\n\nrender_deployment_composition()", 1
        )[0]
        self.assertIn('-f "$product_compose"', provider_proof)
        self.assertIn('-f "$product_check_compose"', provider_proof)
        deployment_export = 'export PROVIDER_DEPLOYMENT="$project"'
        composition_render = 'rendered_composition="$(\n        run_bounded 60s docker compose'
        self.assertLess(
            provider_proof.index(deployment_export),
            provider_proof.index(composition_render),
        )

        renderer = runtime.split(
            "\nrender_deployment_composition() (\n", 1
        )[1].split("\n)\n\nexport_capability_provider_inputs()", 1)[0]
        for compose_input in (
            '-f "$shared_compose"',
            '-f "$target_compose"',
            '-f "$provider_compose"',
            '-f "$product_compose"',
            '-f "$provider_deployment_compose"',
        ):
            self.assertEqual(renderer.count(compose_input), 1)
        self.assertNotIn("E01_BINDING_CONFIG_PATH", runtime)
        self.assertNotIn("INTERPRETER_CONFIG_PATH", runtime)
        self.assertEqual(
            renderer.count(
                'compose_files+=(-f "$provider_localhost_compose")'
            ),
            1,
        )
        self.assertIn(
            'LOCALHOST_CA_CERTIFICATE_PATH="$localhost_ca_certificate"',
            renderer,
        )

        captured_compose = runtime.split(
            "\nrun_captured_deployment_compose() {\n", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn(
            '--project-directory "$repo_root" -f "$composition"',
            captured_compose,
        )

        up_body = runtime.split("\nrun_deployment_up() (\n", 1)[1].split(
            "\n)\n\ninitialization_started=0", 1
        )[0]
        continued_up_body = re.sub(r"\\\n[ \t]*", " ", up_body)
        for required in (
            '"$image_identity_resolver" provider "$provider_tag" "$provider_input_id"',
            "validate-startup /run/config/magnet-provider/provider.toml",
            "stop_provider_and_require_stable_stop",
            'up -d --wait --wait-timeout "$provider_startup_wait_seconds"',
            '--no-deps --no-build --pull never --force-recreate provider',
            'provider "$provider_image_id"',
        ):
            self.assertIn(required, continued_up_body)
        self.assertLess(
            continued_up_body.index("require_provider_contract_inventory"),
            continued_up_body.index("stop_provider_and_require_stable_stop"),
        )
        self.assertRegex(
            continued_up_body,
            r'"\$image_identity_resolver" runner "\$runner_tag" '
            r'"\$runner_input_id"\s+"\$runner" "\$runner_contract" '
            r'"\$target"',
        )
        self.assertEqual(
            continued_up_body.count("require_deployment_resource_ownership"),
            2,
        )
        self.assertEqual(continued_up_body.count("require_running_service_image"), 2)
        self.assertRegex(
            continued_up_body,
            r'up -d --no-deps --no-build --pull never\s+"\$product_runner_service"',
        )
        self.assertRegex(
            continued_up_body,
            r'require_running_service_image\s+"\$project"\s+'
            r'"\$composition_snapshot"\s+"\$product_runner_service"\s+'
            r'"\$runner_image_id"',
        )
        self.assertNotIn("--remove-orphans", continued_up_body)
        self.assertIn("readonly provider_stop_grace_seconds=600", runtime)
        self.assertIn(
            "readonly provider_maximum_shutdown_drain_seconds=330",
            runtime,
        )
        self.assertEqual(compose.count("${PROVIDER_STOP_GRACE_SECONDS:"), 1)
        self.assertEqual(
            compose.count("${PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS:"),
            1,
        )
        self.assertNotIn("magnet-deploy-runner-$runner", runtime)

    def test_lock_renderer_has_one_narrow_networked_boundary(self) -> None:
        lock_compose = (
            REVIEWED_ROOT / "compose/lock.yml"
        ).read_text(encoding="utf-8")
        for required in (
            '${LOCK_UID:?set LOCK_UID}:${LOCK_GID:?set LOCK_GID}',
            "read_only: true",
            "- ALL",
            "- no-new-privileges:true",
            "${DEPENDENCY_LOCK_INTENT:?set DEPENDENCY_LOCK_INTENT}:/work/pyproject.toml:ro",
            "--generate-hashes",
            "x86_64-manylinux_2_17",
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

    def test_public_make_targets_route_canonical_actions(self) -> None:
        makefile = (REVIEWED_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("override PROVIDER_LOCALHOST := 0", makefile)
        for target, action in (
            ("provider/deployment/config", "config"),
            ("provider/deployment/config/localhost", "config"),
            ("provider/deployment/up", "up"),
            ("provider/deployment/up/localhost", "up"),
            ("provider/deployment/status", "status"),
            ("provider/deployment/down", "down"),
            ("provider/test/runtime", "provider-check"),
            (
                "provider/test/resilience",
                "provider-interpreter-outage-check",
            ),
            ("runner/test/runtime", "runner-check"),
        ):
            self.assertIn(
                f"{target}: override PROVIDER_DEPLOYMENT_ACTION := {action}",
                makefile,
            )
        self.assertIn(
            "provider/deployment/config/localhost "
            "provider/deployment/up/localhost: override PROVIDER_LOCALHOST := 1",
            makefile,
        )

    def test_make_fixes_the_reviewed_compose_path_and_refuses_root(self) -> None:
        makefile = (REVIEWED_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("override TEST_COMPOSE_FILE := compose/test.yml", makefile)
        self.assertIn("override TEST_BASE_IMAGE :=", makefile)
        self.assertIn("override NON_ROOT_GUARD", makefile)
        self.assertIn(
            "override TEST_COMPOSE_RUN_CMD := $(TEST_COMPOSE_CMD) run "
            "--pull never --rm --no-deps --no-TTY",
            makefile,
        )
        for program in (
            "verify_upstream_http_signing.py",
            "render_upstream_projection.py",
        ):
            self.assertIn(
                f"python-unit-test-runner -P /test-suites/repository/{program}",
                makefile,
            )
        self.assertNotIn("/test-suites/repository/run_unittest.py", makefile)
        self.assertIn(
            "check/container-posture test/unit test/contract test/integration: "
            "check/test-image",
            makefile,
        )
        image_recipe = makefile.split(
            "\ncheck/test-image:\n", 1
        )[1].split("\n\n", 1)[0]
        self.assertIn("docker image inspect", image_recipe)
        self.assertIn("$(TEST_BASE_IMAGE)", image_recipe)
        self.assertIn("$(TEST_COMPOSE_CMD) config --quiet", image_recipe)
        self.assertIn(
            "$(TEST_COMPOSE_CMD) build python-unit-test-runner",
            image_recipe,
        )
        self.assertIn(
            "provider/image/build: override PROVIDER_DEPLOYMENT_ACTION := provider-build",
            makefile,
        )
        self.assertIn(
            "runner/image/build: override PROVIDER_DEPLOYMENT_ACTION := runner-build",
            makefile,
        )
        self.assertNotIn("magnet-deploy/provider:inputs-", makefile)
        for target, suite in (
            ("check/container-posture", "/test-suites/repository"),
            ("test/unit", "/test-suites/unit"),
            ("test/contract", "/test-suites/contract"),
            ("test/integration", "/test-suites/integration"),
        ):
            marker = f"\n{target}:\n"
            self.assertIn(marker, makefile)
            recipe = makefile.split(marker, 1)[1].split("\n\n", 1)[0]
            with self.subTest(target=target):
                self.assertIn("$(TEST_COMPOSE_RUN_CMD)", recipe)
                self.assertEqual(
                    next(
                        line.strip()
                        for line in recipe.splitlines()
                        if "python-unit-test-runner" in line
                    ),
                    f"python-unit-test-runner {suite}",
                )
                self.assertNotIn("--entrypoint", recipe)
                self.assertNotIn("--build", recipe)
        base_build = makefile.split(
            "\ntest-image/base/build:\n", 1
        )[1].split("\n\n", 1)[0]
        self.assertIn("containers/test/Dockerfile.base", base_build)
        self.assertIn("--tag \"$(TEST_BASE_IMAGE)\"", base_build)
        self.assertIn("test/contract:", makefile)
        self.assertIn("test/integration:", makefile)
        self.assertIn(
            "upstream-contracts/check upstream-contracts/write:",
            makefile,
        )
        self.assertIn("NMR_API_V1_DIR must be an absolute checkout path", makefile)
        for git_operation in ("cat-file", "archive"):
            self.assertIn(
                "GIT_NO_REPLACE_OBJECTS=1 git -C \"$$NMR_API_V1_DIR\" "
                f"{git_operation}",
                makefile,
            )
        self.assertIn("--source-revision $(NMR_API_V1_REVISION)", makefile)
        check_dependencies = set(
            next(
                line for line in makefile.splitlines() if line.startswith("check: ")
            ).split()[1:]
        )
        self.assertLessEqual(
            {"check/runner-selector", "check/container-posture"},
            check_dependencies,
        )
        self.assertIn("scripts/dependency-lock.sh write", makefile)
        self.assertIn("scripts/dependency-lock.sh check", makefile)
        self.assertIn("runner/lock/write:", makefile)
        self.assertIn("runner/lock/check:", makefile)
        self.assertIn("runner/lock/upgrade:", makefile)
        self.assertIn("runner/list:", makefile)
        self.assertIn("scripts/list-runner-targets.sh", makefile)
        self.assertIn("check/runner-selector:", makefile)
        self.assertIn('scripts/runner-lock.sh "$(RUNNER_LOCK_ACTION)"', makefile)

        help_recipe = makefile.split("help:", 1)[1].split("\nrunner/list:", 1)[0]
        help_targets = set(re.findall(r"'  make ([^ ']+)", help_recipe))
        phony_targets = set(
            next(
                line for line in makefile.splitlines() if line.startswith(".PHONY: ")
            ).split()[1:]
        )
        self.assertLessEqual(help_targets, phony_targets)
        # Help is a stable command index, not a copy fixture. Operator prose
        # remains free to improve without weakening target discoverability.
        undocumented_internal_targets = {
            "check/test-image",
            "check/e01-runner-inputs",
            "check/provider-credential-install",
            "check/runner-selector",
        }
        self.assertEqual(
            help_targets | {"help"},
            phony_targets - undocumented_internal_targets,
        )

        runner_script = (
            REVIEWED_ROOT / "scripts/runner-lock.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("--no-TTY runner-lock-renderer", runner_script)
        for deadline in (
            "readonly build_timeout=15m",
            "readonly resolve_timeout=15m",
            "readonly cleanup_timeout=60s",
            'timeout --foreground --kill-after=30s "$deadline"',
        ):
            with self.subTest(deadline=deadline):
                self.assertIn(deadline, runner_script)

        dependency_lock_script = (
            REVIEWED_ROOT / "scripts/dependency-lock.sh"
        ).read_text(encoding="utf-8")
        for transaction_fact in (
            'flock -x -w "$lock_wait_seconds"',
            'readonly project="magnet-deploy-${repo_digest:0:12}-dependency-lock"',
            'DEPENDENCY_LOCK_INTENT="$intent_snapshot"',
            'timeout --foreground --kill-after=30s "$deadline"',
            'cmp -s -- "$lock_snapshot" "$lock"',
            'mv -f -- "$stage" "$lock"',
        ):
            with self.subTest(transaction_fact=transaction_fact):
                self.assertIn(transaction_fact, dependency_lock_script)

        dockerfile = (
            REVIEWED_ROOT / "containers/test/Dockerfile"
        ).read_text(encoding="utf-8")
        self.assertIn("tests/contract /test-suites/contract", dockerfile)
        self.assertIn("tests/integration /test-suites/integration", dockerfile)
        self.assertIn(
            "contracts/vectors/attempt_keys.v1.json "
            "/contracts/vectors/attempt_keys.v1.json",
            dockerfile,
        )
        self.assertIn(
            "contracts/vectors/run_generations.v1.json "
            "/contracts/vectors/run_generations.v1.json",
            dockerfile,
        )
        self.assertIn(
            "contracts/upstream/nmr_api_v1 /contracts/upstream/nmr_api_v1",
            dockerfile,
        )
        self.assertIn(
            "containers/runner-lock/seed-and-compile.sh "
            "/reviewed-root/containers/runner-lock/seed-and-compile.sh",
            dockerfile,
        )
        self.assertIn(
            "scripts/list-runner-targets.sh "
            "/reviewed-root/scripts/list-runner-targets.sh",
            dockerfile,
        )
        self.assertIn(
            "scripts/dependency-lock.sh /reviewed-root/scripts/dependency-lock.sh",
            dockerfile,
        )


def _policy_lines(path: Path) -> list[str]:
    return _policy_lines_from_text(path.read_text(encoding="utf-8"))


def _copy_default_product_deployment(root: Path) -> None:
    sources = (
        "products/default/deployment.toml.example",
        "products/default/provider-deployment.toml",
        "models/e_01_jvae_nmrexp/provider/deployment.toml",
        "scripts/toml-to-bash.py",
    )
    for relative in sources:
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REVIEWED_ROOT / relative, destination)


def _select_two_capability_product(root: Path) -> None:
    fixture = Path(__file__).parent / "fixtures/image-build-inputs"
    shutil.copy2(
        fixture / "provider-deployment-two-capabilities.toml",
        root / "products/default/provider-deployment.toml",
    )
    destination = root / "models/other/provider/deployment.toml"
    destination.parent.mkdir(parents=True)
    shutil.copy2(fixture / "capability-deployment-other.toml", destination)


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
