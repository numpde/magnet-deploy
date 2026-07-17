from __future__ import annotations

import os
from pathlib import Path
import re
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
    def test_docker_context_is_deny_by_default(self) -> None:
        lines = _policy_lines(REVIEWED_ROOT / ".dockerignore")
        self.assertEqual(lines[0], "*")
        # Static context admission is deliberately review-locked. Only the
        # now-consumed top-level runner sources join the generic declaration
        # and lock convention. Provider packaging admits only its one consumed
        # dependency-light model leaf; that admission is not a future wildcard.
        self.assertEqual(
            {
                line
                for line in lines
                if line.startswith("!") and not line.startswith("!models")
            },
            {
                "!.dockerignore",
                "!Makefile",
                "!pyproject.toml",
                "!requirements.lock",
                "!magnet_provider/",
                "!magnet_provider/**",
                "!contracts/",
                "!contracts/vectors/",
                "!contracts/vectors/attempt_keys.v1.json",
                "!contracts/vectors/run_generations.v1.json",
                "!contracts/upstream/",
                "!contracts/upstream/nmr_api_v1/",
                "!contracts/upstream/nmr_api_v1/**/*.json",
                "!tests/",
                "!tests/**",
                "!compose/",
                "!compose/test.yml",
                "!compose/lock.yml",
                "!compose/runner-lock.yml",
                "!containers/",
                "!containers/test/",
                "!containers/test/Dockerfile",
                "!containers/test/Dockerfile.base",
                "!containers/lock/",
                "!containers/lock/Dockerfile",
                "!containers/lock/Dockerfile.dockerignore",
                "!containers/runner-lock/",
                "!containers/runner-lock/seed-and-compile.sh",
                "!repository_checks/",
                "!repository_checks/**",
                "!scripts/",
                "!scripts/dependency-lock.sh",
                "!scripts/list-runner-targets.sh",
                "!scripts/runner-lock.sh",
                "!scripts/runner-runtime.sh",
            },
        )
        self.assertEqual(
            {line for line in lines if line.startswith("!models")},
            {
                "!models/",
                "!models/*/",
                "!models/*/runner/",
                "!models/*/runner/*.py",
                "!models/*/runner/*-input.json",
                "!models/*/runner/*.sha256",
                "!models/*/runner/*-entrypoint.sh",
                "!models/*/runner/pyproject.toml",
                "!models/*/runner/serve-check.compose.yml",
                "!models/*/runner/serve.compose.yml",
                "!models/*/runner/serve.sh",
                "!models/*/runner/targets/",
                "!models/*/runner/targets/*/",
                "!models/*/runner/targets/*/Dockerfile.lock",
                "!models/*/runner/targets/*/Dockerfile.lock.dockerignore",
                "!models/*/runner/targets/*/Dockerfile.runner",
                "!models/*/runner/targets/*/Dockerfile.runner.dockerignore",
                "!models/*/runner/targets/*/requirements.lock",
                "!models/*/runner/targets/*/serve.compose.yml",
                "!models/e_01_jvae_nmrexp/magnet/",
                "!models/e_01_jvae_nmrexp/magnet/stairway/",
                "!models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/",
                "!models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input/",
                "!models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input/__init__.py",
            },
        )
        for required in (
            "models/*/*",
            "models/*/runner/*",
            "!models/*/runner/*.py",
            "!models/*/runner/*-input.json",
            "!models/*/runner/*.sha256",
            "!models/*/runner/*-entrypoint.sh",
            "!models/*/runner/serve-check.compose.yml",
            "!models/*/runner/serve.compose.yml",
            "!models/*/runner/serve.sh",
            "models/*/runner/targets/*/*",
            "!models/*/runner/pyproject.toml",
            "!models/*/runner/targets/*/Dockerfile.lock",
            "!models/*/runner/targets/*/Dockerfile.lock.dockerignore",
            "!models/*/runner/targets/*/Dockerfile.runner",
            "!models/*/runner/targets/*/Dockerfile.runner.dockerignore",
            "!models/*/runner/targets/*/requirements.lock",
            "!models/*/runner/targets/*/serve.compose.yml",
        ):
            with self.subTest(required=required):
                self.assertIn(required, lines)
        self.assertNotIn("!models/**", lines)
        for required_exclusion in (
            "contracts/*",
            "contracts/vectors/*",
            "contracts/upstream/*",
            "compose/*",
            "containers/*",
            "containers/test/*",
            "containers/lock/*",
            "containers/runner-lock/*",
            "scripts/*",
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

    def test_make_fixes_the_reviewed_compose_path_and_refuses_root(self) -> None:
        makefile = (REVIEWED_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn("override TEST_COMPOSE_FILE := compose/test.yml", makefile)
        self.assertIn("override TEST_BASE_IMAGE :=", makefile)
        self.assertIn("override NON_ROOT_GUARD", makefile)
        upstream_recipe = makefile.split(
            "\nupstream-contracts/render: check/test-image\n", 1
        )[1].split("\ne01-closure/check:\n", 1)[0]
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
                self.assertEqual(
                    next(
                        line.strip()
                        for line in recipe.splitlines()
                        if "python-unit-test-runner" in line
                    ),
                    f"python-unit-test-runner {suite}",
                )
                self.assertNotIn("--entrypoint", recipe)
                self.assertIn("--pull never", recipe)
                self.assertNotIn("--build", recipe)
        base_build = makefile.split(
            "\ntest-image/base/build:\n", 1
        )[1].split("\n\n", 1)[0]
        self.assertIn("containers/test/Dockerfile.base", base_build)
        self.assertIn("--tag \"$(TEST_BASE_IMAGE)\"", base_build)
        self.assertIn("test/contract:", makefile)
        self.assertIn("test/integration:", makefile)
        self.assertIn("upstream-contracts/check:", makefile)
        self.assertIn("upstream-contracts/write:", makefile)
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
        self.assertLessEqual(
            {
                "check",
                "test-image/base/build",
                "runner/list",
                "runner/lock/check",
                "runner/lock/write",
                "runner/lock/upgrade",
                "lock/check",
                "lock/write",
                "upstream-contracts/check",
                "upstream-contracts/write",
                "e01-closure/check",
                "e01-closure/write",
                "check/container-posture",
                "test/unit",
                "test/contract",
                "test/integration",
                "test",
            },
            help_targets,
        )
        for operator_fact in (
            "Resolver lanes are networked.",
            "make test-image/base/build",
            "Default checks rebuild current source without network access.",
            "Check lanes do not write the checkout.",
            "models/<RUNNER>/runner/targets/<TARGET>/requirements.lock",
            "contracts/upstream/nmr_api_v1",
            "E01 source plus derived runner hashes/context",
            "Exact alias for make check.",
            'NMR_API_V1_DIR="$$HOME/repos/nmr-api-v1"',
            'MAGNET_DIR="$$HOME/repos/magnet"',
        ):
            with self.subTest(operator_fact=operator_fact):
                self.assertIn(operator_fact, help_recipe)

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
