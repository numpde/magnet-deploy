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

    def test_runner_image_selection_requires_its_target_label(self) -> None:
        resolver = REVIEWED_ROOT / "scripts/resolve-image-identity.sh"
        reference = "magnet-deploy/runner:inputs-test-cpu-x86_64"
        input_id = f"sha256:{'3' * 64}"
        environment = os.environ.copy() | {
            "PATH": f"/test-tools:{os.environ['PATH']}",
            "FAKE_DOCKER_IMAGE_ID": f"sha256:{'1' * 64}",
            "FAKE_DOCKER_IMAGE_INPUT_ID": input_id,
            "FAKE_DOCKER_IMAGE_REVISION": "2" * 40,
            "FAKE_DOCKER_RUNNER_TARGET": "cuda13-x86_64",
        }

        result = subprocess.run(
            [str(resolver), "runner", reference, input_id, "cpu-x86_64"],
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("requires target cpu-x86_64", result.stderr)
        self.assertIn("records cuda13-x86_64", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_localhost_trust_requires_the_explicit_operator_lane(self) -> None:
        script = REVIEWED_ROOT / "scripts/provider-deployment.sh"
        base_environment = os.environ.copy() | {
            "DEPLOYMENT_INPUT": "test-deployment",
            "DEPLOYMENT_INPUT_ORIGIN": "command line",
            "RUNNER_INPUT": "valid_runner",
            "TARGET_INPUT": "valid_target",
            "RUNNER_INPUT_ORIGIN": "command line",
            "TARGET_INPUT_ORIGIN": "command line",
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

    def test_named_deployment_initialization_is_scoped_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory) / "checkout"
            scripts = root / "scripts"
            scripts.mkdir(parents=True)
            for name in (
                "operator-input.sh",
                "provider-deployment.sh",
                "provider-secret-access.sh",
            ):
                shutil.copy2(REVIEWED_ROOT / "scripts" / name, scripts / name)
            config = root / "config"
            config.mkdir()
            (config / "provider.toml.example").write_text(
                "provider config\n", encoding="ascii"
            )
            endpoint = root / "secrets/openai-chat-completions.d"
            endpoint.mkdir(parents=True)
            (endpoint / "10-remote.toml.example").write_text(
                "endpoint config\n", encoding="ascii"
            )
            environment = os.environ.copy() | {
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

            first = initialize()
            (config / "deployments/local-a/provider.toml").write_text(
                "operator config\n", encoding="ascii"
            )
            (endpoint / "10-remote.toml.example").write_text(
                "updated endpoint config\n", encoding="ascii"
            )
            second = initialize()
            installed_example = (
                root
                / "secrets/deployments/local-a/openai-chat-completions.d"
                / "10-remote.toml.example"
            )
            example_inode = installed_example.stat().st_ino
            third = initialize()

            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(third.returncode, 0, third.stderr)
            self.assertEqual(
                (root / "config/deployments/local-a/provider.toml").read_text(),
                "operator config\n",
            )
            self.assertEqual(
                installed_example.read_text(),
                "updated endpoint config\n",
            )
            self.assertEqual(installed_example.stat().st_ino, example_inode)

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

        provider_check = (
            REVIEWED_ROOT / "compose/provider-check.yml"
        ).read_text(encoding="utf-8")
        for service in ("runner", "provider"):
            self.assertIn(
                f'  {service}:\n    restart: "no"',
                provider_check,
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
        self.assertIn("magnet_provider.provider_process", dockerfile)
        self.assertIn('ARG IMAGE_INPUT_ID', dockerfile)
        self.assertIn('io.magnet.image.input-id="$IMAGE_INPUT_ID"', dockerfile)
        self.assertIn(
            f"install -d -o {provider_uid} -g {provider_uid} -m 0700 "
            "/var/lib/magnet-provider",
            dockerfile,
        )
        self.assertNotIn("requirements.lock /tmp", dockerfile)

        compose = (
            REVIEWED_ROOT / "compose/provider.yml"
        ).read_text(encoding="utf-8")
        for required in (
            f'user: "{provider_uid}:{provider_uid}"',
            "read_only: true",
            "- no-new-privileges:true",
            "pids_limit: 64",
            "mem_limit: 256m",
            "memswap_limit: 256m",
            "condition: service_started",
            "runner-session:/run/magnet",
            "provider-state:/var/lib/magnet-provider",
            "/run/magnet-provider:size=64k,mode=0700,noexec,nosuid,nodev",
            f"uid={provider_uid},gid={provider_uid}",
            "/run/config/magnet-provider/provider.toml",
            "/run/secrets/magnet-provider/provider.signing.private.json",
            "/run/secrets/magnet-provider/openai-chat-completions.d",
            "magnet_provider.provider_process",
            "PROVIDER_STOP_GRACE_SECONDS",
            "PROVIDER_STARTUP_WAIT_SECONDS",
        ):
            with self.subTest(required=required):
                self.assertIn(required, compose)
        for forbidden in (
            "privileged:",
            "network_mode: host",
            "/var/run/docker.sock",
            "restart: always",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, compose)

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
            "PROVIDER_CHECK_CA_BUNDLE",
            "PROVIDER_CHECK_FIXTURE_DIRECTORY",
        ):
            self.assertIn(required, check_compose)
        self.assertNotIn("/var/run/docker.sock", check_compose)

        runtime = (
            REVIEWED_ROOT / "scripts/provider-deployment.sh"
        ).read_text(encoding="utf-8")
        self.assertIn('readonly provider_compose="$repo_root/compose/provider.yml"', runtime)
        self.assertIn(
            'readonly deployment_project="magnet-deploy-provider-$deployment"',
            runtime,
        )
        self.assertIn('runtime_directory=/run/magnet-deploy', runtime)
        self.assertIn('runtime_directory="/run/user/$operator_uid"', runtime)
        for required in (
            'readonly provider_image_repository="magnet-deploy/provider"',
            'readonly provider_startup_wait_seconds=120',
            'readonly runner_startup_wait_seconds=45',
            '--wait-timeout "$provider_startup_wait_seconds"',
            "--force-recreate provider",
            'RUNNER_IMAGE_REF="$runner_compose_image_ref"',
            'PROVIDER_IMAGE_REF="$provider_compose_image_ref"',
            'com.docker.compose.project.working_dir',
            '--project-directory "$repo_root"',
        ):
            self.assertIn(required, runtime)
        up_branch = runtime.split("    up)\n", 1)[1].split("        ;;\n", 1)[0]
        continued_up_branch = re.sub(r"\\\n[ \t]*", "", up_branch)
        first_checkout_check = continued_up_branch.index(
            "require_selected_checkout"
        )
        final_checkout_check = continued_up_branch.rindex("require_selected_checkout")
        self.assertLess(
            first_checkout_check,
            continued_up_branch.index("select_exact_stack_images"),
        )
        self.assertLess(
            continued_up_branch.index("compose_deployment 60s config"),
            final_checkout_check,
        )
        self.assertLess(
            final_checkout_check,
            continued_up_branch.index("validate-startup"),
        )
        ordered_replacement_facts = (
            "select_exact_stack_images",
            "require_owned_deployment_project up-safe",
            "validate-startup",
            "compose_deployment 11m stop provider",
            "compose_deployment 2m up -d --wait",
            'require_running_service_image runner "$runner_compose_image_ref"',
            "compose_deployment 3m up -d --wait",
            'require_running_service_image provider "$provider_compose_image_ref"',
        )
        offsets = [
            continued_up_branch.index(fact)
            for fact in ordered_replacement_facts
        ]
        self.assertEqual(offsets, sorted(offsets))
        stack_selection = runtime.split(
            "\nselect_exact_stack_images() {\n", 1
        )[1].split("\n}\n", 1)[0]
        self.assertLess(
            stack_selection.index('"$image_identity_resolver" runner'),
            stack_selection.index('"$image_identity_resolver" provider'),
        )
        compose_deployment = runtime.split(
            "\ncompose_deployment() {\n", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn('-f "$deployment_compose_snapshot"', compose_deployment)
        base_compose_branch = compose_deployment.split("\n    else\n", 1)[1].split(
            'if [[ "$localhost" == 1 ]]; then\n', 1
        )[0]
        for compose_input in (
            '-f "$shared_compose"',
            '-f "$target_compose"',
            '-f "$provider_compose"',
            '-f "$provider_deployment_compose"',
        ):
            self.assertIn(compose_input, base_compose_branch)
        self.assertEqual(
            compose_deployment.count(
                'compose_files+=(-f "$provider_localhost_compose")'
            ),
            1,
        )
        localhost_branch = compose_deployment.split(
            'if [[ "$localhost" == 1 ]]; then\n', 1
        )[1].split("\n        fi", 1)[0]
        self.assertIn(
            'LOCALHOST_CA_CERTIFICATE_PATH="$localhost_ca_certificate"',
            localhost_branch,
        )
        self.assertIn(
            'compose_files+=(-f "$provider_localhost_compose")',
            localhost_branch,
        )
        self.assertIn(
            'docker compose -p "$deployment_project"',
            compose_deployment,
        )
        self.assertNotIn("DEV_LOCAL_CA_CERTIFICATE", runtime)
        self.assertLess(
            continued_up_branch.index(
                'deployment_compose_snapshot="$compose_snapshot"'
            ),
            continued_up_branch.index("validate-startup"),
        )
        provider_build = runtime.rsplit("\n    provider-build)\n", 1)[1].split(
            "\n        ;;", 1
        )[0]
        continued_provider_build = re.sub(r"\\\n[ \t]*", "", provider_build)
        self.assertLess(
            continued_provider_build.index(
                '"$image_build_inputs" materialize provider'
            ),
            continued_provider_build.index("docker build --pull"),
        )
        self.assertLess(
            provider_build.index("docker build --pull"),
            provider_build.index(
                'require_built_image_identity provider "$provider_image_ref"'
            ),
        )
        self.assertNotIn("RUNNER_TARGET", provider_build)
        self.assertIn('--build-arg "IMAGE_INPUT_ID=$provider_input_id"', provider_build)
        self.assertIn('"$build_context"', provider_build)
        self.assertNotIn('"$repo_root"', provider_build)
        runner_build = runtime.rsplit("\n    runner-build)\n", 1)[1].split(
            "\n        ;;", 1
        )[0]
        continued_runner_build = re.sub(r"\\\n[ \t]*", "", runner_build)
        self.assertEqual(
            runner_build.count('--build-arg "RUNNER_TARGET=$target"'),
            1,
        )
        self.assertLess(
            continued_runner_build.index(
                '"$image_build_inputs" materialize runner'
            ),
            continued_runner_build.index("docker build --pull"),
        )
        self.assertIn('--build-arg "IMAGE_INPUT_ID=$runner_input_id"', runner_build)
        self.assertIn('"$build_context"', runner_build)
        self.assertNotIn('"$repo_root"', runner_build)
        self.assertLess(
            runner_build.index('--build-arg "RUNNER_TARGET=$target"'),
            runner_build.index(
                'require_built_image_identity runner "$runner_image_ref"'
            ),
        )
        self.assertNotIn("mutable image tags", up_branch)
        down_branch = runtime.split("    down)\n", 1)[1].split("        ;;\n", 1)[0]
        continued_down_branch = re.sub(r"\\\n[ \t]*", "", down_branch)
        self.assertLess(
            continued_down_branch.index("require_owned_deployment_project"),
            continued_down_branch.index("compose_teardown"),
        )
        stop_call = (
            'compose_teardown 11m stop --timeout '
            '"$provider_stop_grace_seconds" provider'
        )
        down_call = (
            'compose_teardown 11m down --timeout '
            '"$provider_stop_grace_seconds" --remove-orphans'
        )
        self.assertIn(stop_call, continued_down_branch)
        self.assertIn(down_call, continued_down_branch)
        self.assertLess(
            continued_down_branch.index(stop_call),
            continued_down_branch.index(down_call),
        )
        compose_teardown = runtime.split(
            "\ncompose_teardown() {\n", 1
        )[1].split("\n}\n", 1)[0]
        self.assertNotIn("--volumes", continued_down_branch)
        self.assertIn('-f "$provider_teardown_compose"', compose_teardown)
        self.assertNotIn('$shared_compose', compose_teardown)
        self.assertNotIn('$target_compose', compose_teardown)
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
            ("provider/test/runtime", "check"),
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
        for retired_target in (
            "provider/serve/config",
            "provider/serve/up",
            "provider/serve/dev-local/config",
            "provider/serve/dev-local/up",
            "provider/serve/status",
            "provider/serve/check",
            "provider/serve/down",
            "runner/serve/check",
            "runner/serve/config:",
            "runner/serve/up:",
            "runner/serve/status:",
            "runner/serve/down:",
        ):
            self.assertNotIn(retired_target, makefile)
        self.assertNotIn("\nlock/write:", makefile)
        self.assertNotIn("\nlock/check:", makefile)
        self.assertNotIn("DEV_LOCAL_CA_CERTIFICATE", makefile)
        self.assertIn("provider/lock/write:", makefile)
        self.assertIn("provider/lock/check:", makefile)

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
        upstream_recipe = makefile.split(
            "\nupstream-contracts/check upstream-contracts/write:\n", 1
        )[1].split("\ne01-closure/check e01-closure/write:\n", 1)[0]
        self.assertEqual(upstream_recipe.count("--entrypoint python"), 2)
        self.assertNotIn("--build", upstream_recipe)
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
        self.assertIn("git -C \"$$NMR_API_V1_DIR\" archive", makefile)
        self.assertEqual(makefile.count("GIT_NO_REPLACE_OBJECTS=1 git -C"), 2)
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
