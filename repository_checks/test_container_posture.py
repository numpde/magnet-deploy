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
            "make",
            "dependencies",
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
                if admission.startswith("!make/"):
                    self.assertIn(admission, {"!make/", "!make/bootstrap/", "!make/bootstrap/acquisition/",
                                              "!make/bootstrap/acquisition/**", "!make/bootstrap/release.json"})

        # Recursive admission is exceptional. Exact leaves may evolve with a
        # real Dockerfile consumer without creating a third inventory here.
        self.assertEqual(
            {line for line in admissions if "**" in line},
            {
                "!make/bootstrap/acquisition/**",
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
        production_compose = [REVIEWED_ROOT / "compose/provider.yaml", REVIEWED_ROOT / "compose/worker.yaml"]
        self.assertGreater(len(production_compose), 1)
        for path in production_compose:
            with self.subTest(path=path):
                compose = path.read_text(encoding="utf-8")
                self.assertIn("restart: unless-stopped", compose)
                self.assertNotIn('restart: "no"', compose)
                self.assertNotIn("restart: always", compose)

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
            '"3.14"',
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
