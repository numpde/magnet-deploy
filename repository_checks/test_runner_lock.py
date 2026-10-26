"""Check runner inventories, target locks and host-side publication mechanics.

Installer posture checks inspect source declarations, not live cache hits or
network/GPU behavior. Script fixtures use the reviewed Docker test double.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
MODELS_ROOT = REVIEWED_ROOT / "models"
RUNNER_LIST = REVIEWED_ROOT / "scripts/list-runner-targets.sh"
RUNNER_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
PIN_RE = re.compile(r"^([a-z0-9][a-z0-9.-]*)==([^\s\\]+) \\$")
HASH_RE = re.compile(r"^    --hash=sha256:[0-9a-f]{64}( \\)?$")
SOURCE_DIRECTIVE_RE = re.compile(r"^(--(?:extra-)?index-url|--find-links) ([^\s]+)$")


class RunnerDeclarationTests(unittest.TestCase):
    def test_runner_inventory_is_generic_deterministic_and_current(self) -> None:
        current = _run_inventory(REVIEWED_ROOT)
        expected = [
            f"RUNNER={runner_root.parent.name} TARGET={target_root.name}"
            for runner_root in _declarations()
            for target_root in sorted((runner_root / "targets").iterdir())
            if target_root.is_dir() and not target_root.is_symlink()
        ]
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertEqual(current.stdout.splitlines(), expected)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_inventory_script(root)
            _write_inventory_declaration(root, "zeta_runner", ("gpu_b", "cpu_a"))
            _write_inventory_declaration(root, "alpha_runner", ("target_b", "target_a"))

            generic = _run_inventory(root)

            self.assertEqual(generic.returncode, 0, generic.stderr)
            self.assertEqual(
                generic.stdout.splitlines(),
                [
                    "RUNNER=alpha_runner TARGET=target_a",
                    "RUNNER=alpha_runner TARGET=target_b",
                    "RUNNER=zeta_runner TARGET=cpu_a",
                    "RUNNER=zeta_runner TARGET=gpu_b",
                ],
            )

    def test_runner_inventory_rejects_malformed_tree_without_partial_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)

            empty = parent / "empty"
            _copy_inventory_script(empty)
            (empty / "models").mkdir()

            no_targets = parent / "no-targets"
            _copy_inventory_script(no_targets)
            _write_inventory_declaration(no_targets, "runner_one", ())

            invalid_name = parent / "invalid-name"
            _copy_inventory_script(invalid_name)
            _write_inventory_declaration(invalid_name, "alpha_runner", ("cpu",))
            _write_inventory_declaration(invalid_name, "bad-name", ("cpu",))

            symlinked = parent / "symlinked"
            _copy_inventory_script(symlinked)
            runner_root = symlinked / "models/runner_one/runner"
            (runner_root / "targets").mkdir(parents=True)
            (runner_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            outside = parent / "outside-target"
            outside.mkdir()
            (runner_root / "targets/cpu").symlink_to(outside, target_is_directory=True)

            for root in (empty, no_targets, invalid_name, symlinked):
                with self.subTest(root=root.name):
                    result = _run_inventory(root)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")

    def test_every_declaration_and_target_is_complete_and_locked(self) -> None:
        declarations = _declarations()
        self.assertTrue(declarations)

        for runner_root in declarations:
            runner = runner_root.parent.name
            self.assertRegex(runner, RUNNER_RE)
            self.assertFalse(runner_root.is_symlink())
            self.assertFalse((runner_root / "pyproject.toml").is_symlink())
            self.assertFalse((runner_root / "targets").is_symlink())
            project = tomllib.loads(
                (runner_root / "pyproject.toml").read_text(encoding="utf-8")
            )
            target_groups = project.get("dependency-groups", {})
            self.assertTrue(target_groups, f"runner has no admitted targets: {runner}")
            _assert_runner_posture(self, runner_root, runner)
            target_roots = {
                path.name: path
                for path in (runner_root / "targets").iterdir()
                if path.is_dir() and not path.is_symlink()
            }
            self.assertEqual(set(target_groups), set(target_roots))

            common = dict(
                _exact_requirement(value)
                for value in project["project"].get("dependencies", [])
            )
            for target, target_root in target_roots.items():
                with self.subTest(runner=runner, target=target):
                    self.assertRegex(target, TARGET_RE)
                    selected = dict(
                        _exact_requirement(value) for value in target_groups[target]
                    )
                    locked = _locked_requirements(target_root / "requirements.lock")
                    self.assertLessEqual(common.items(), locked.items())
                    self.assertLessEqual(selected.items(), locked.items())
                    _assert_target_posture(self, target_root, runner, target)

    def test_shared_installer_cache_canaries_reject_isolation_and_lost_controls(self) -> None:
        dockerfile = next(
            text for root in _declarations()
            if "uv pip install" in (text := (root / "Dockerfile.runner").read_text(encoding="utf-8"))
        )
        for before, after in (
            ("id=magnet-deploy-e01-runner-uv", "id=isolated-runner-uv"),
            ("sharing=locked", "sharing=shared"),
            ("UV_LINK_MODE=copy", "UV_LINK_MODE=hardlink"),
        ):
            with self.subTest(control=before), self.assertRaises(AssertionError):
                _assert_shared_uv_cache(self, dockerfile.replace(before, after))

    def test_shared_cache_allows_one_install_and_an_unrelated_cache(self) -> None:
        dockerfile = """\
RUN --mount=type=cache,id=magnet-deploy-e01-runner-uv,target=/root/.cache/uv,sharing=locked \\
    --mount=type=cache,id=other-build-state,target=/tmp/build-state \\
    export UV_LINK_MODE=copy; \\
    uv pip install --system --require-hashes -r /tmp/requirements.lock
"""
        _assert_shared_uv_cache(self, dockerfile)

    def test_selector_script_rejects_invalid_values_before_docker(self) -> None:
        runner_root = _declarations()[0]
        runner = runner_root.parent.name
        target = next((runner_root / "targets").iterdir()).name
        cases = (
            ({}, "RUNNER must be set on the make command line"),
            (_selector_env("../escape", target), "RUNNER must match"),
            (_selector_env(runner, "missing"), "expected a non-symlink directory"),
        )
        for additions, expected in cases:
            with self.subTest(expected=expected):
                result = _run_script(REVIEWED_ROOT, "check", additions)
                self.assertEqual(result.returncode, 2)
                self.assertIn(expected, result.stderr)

    def test_write_is_atomic_and_check_is_non_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp), initial_lock=b"old\n")
            log = root / "docker.log"
            fake = {"FAKE_DOCKER_LOG": str(log)}
            mismatch = _run_script(
                root,
                "check",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK": "old", "FAKE_LOCK": "new\n"},
            )
            self.assertEqual(mismatch.returncode, 1)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"old\n"))

            written = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK": "old", "FAKE_LOCK": "new\n"},
            )
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
            self.assertEqual(list(lock.parent.glob(".requirements.lock.tmp.*")), [])

            resolver_failure = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK": "new", "FAKE_DOCKER_RUN_STATUS": "7"},
            )
            self.assertEqual(resolver_failure.returncode, 7)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))
            self.assertEqual(list(lock.parent.glob(".requirements.lock.tmp.*")), [])

            build_failure = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_DOCKER_BUILD_STATUS": "6"},
            )
            self.assertEqual(build_failure.returncode, 6)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))
            self.assertEqual(list(lock.parent.glob(".requirements.lock.tmp.*")), [])

            cleanup_failure = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {
                    "FAKE_EXPECT_LOCK": "new",
                    "FAKE_LOCK": "must-not-publish\n",
                    "FAKE_DOCKER_DOWN_STATUS": "9",
                },
            )
            self.assertEqual(cleanup_failure.returncode, 1)
            self.assertIn("runner lock cleanup failed", cleanup_failure.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))

            oversized = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK": "new", "FAKE_LOCK_BYTES": "16777217"},
            )
            self.assertEqual(oversized.returncode, 2)
            self.assertIn("lock renderer exceeded 16777216 bytes", oversized.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))

            lock.unlink()
            missing_upgrade = _run_script(
                root,
                "upgrade",
                _selector_env("runner_one", "cpu_test") | fake,
            )
            self.assertEqual(missing_upgrade.returncode, 2)
            self.assertIn("runner target lock does not exist", missing_upgrade.stderr)

            fresh_write = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK_ABSENT": "1", "FAKE_LOCK": "fresh\n"},
            )
            self.assertEqual(fresh_write.returncode, 0, fresh_write.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"fresh\n"))

            upgraded = _run_script(
                root,
                "upgrade",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK_ABSENT": "1", "FAKE_LOCK": "upgraded\n"},
            )
            self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"upgraded\n"))

            intent = root / "models/runner_one/runner/pyproject.toml"
            drifted = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {
                    "FAKE_EXPECT_LOCK": "upgraded",
                    "FAKE_LOCK": "drifted\n",
                    "FAKE_MUTATE_PATH": str(intent),
                },
            )
            self.assertEqual(drifted.returncode, 2)
            self.assertIn("runner intent changed during lock operation", drifted.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"upgraded\n"))

            operations = [
                "down"
                if " down --remove-orphans" in line
                else "build"
                if " build runner-lock-renderer" in line
                else "run"
                for line in log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(
                operations,
                ["build", "run", "down"] * 3
                + ["build", "down"]
                + ["build", "run", "down", "down"]
                + ["build", "run", "down"] * 4,
            )

    def test_invalid_existing_lock_fails_before_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases = (
                ("empty", b"", "existing runner target lock is empty"),
                (
                    "wrong-target",
                    b"# generated\n"
                    b"#    make runner/lock/write RUNNER=runner_one TARGET=other\nold\n",
                    "does not belong to RUNNER=runner_one TARGET=cpu_test",
                ),
                (
                    "oversized",
                    b"x" * (16 * 1024 * 1024 + 1),
                    "existing runner target lock exceeded 16777216 bytes",
                ),
            )
            for name, content, expected in cases:
                with self.subTest(name=name):
                    root, lock = _fixture_repo(Path(tmp) / name, initial_lock=b"old\n")
                    lock.write_bytes(content)
                    marker = root / "docker-ran"

                    result = _run_script(
                        root,
                        "write",
                        _selector_env("runner_one", "cpu_test")
                        | {"FAKE_DOCKER_MARKER": str(marker)},
                    )

                    self.assertEqual(result.returncode, 2)
                    self.assertIn(expected, result.stderr)
                    self.assertFalse(marker.exists())

    def test_compose_drift_prevents_publication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp), initial_lock=b"old\n")
            compose = root / "compose/runner-lock.yml"

            result = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | {
                    "FAKE_EXPECT_LOCK": "old",
                    "FAKE_LOCK": "must-not-publish\n",
                    "FAKE_MUTATE_PATH": str(compose),
                },
            )

            self.assertEqual(result.returncode, 2)
            self.assertIn("runner lock Compose file changed during lock operation", result.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"old\n"))

    def test_symlinked_target_input_fails_before_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = _fixture_repo(Path(tmp), initial_lock=b"old\n")
            renderer = root / "models/runner_one/runner/targets/cpu_test/Dockerfile.lock"
            renderer.unlink()
            renderer.symlink_to("/dev/null")
            marker = root / "docker-ran"
            result = _run_script(
                root,
                "check",
                _selector_env("runner_one", "cpu_test")
                | {"FAKE_LOCK": "old\n", "FAKE_DOCKER_MARKER": str(marker)},
            )
            self.assertEqual(result.returncode, 2)
            self.assertFalse(marker.exists())

    def test_compose_project_identity_is_checkout_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            projects = []
            for checkout in ("one", "two"):
                root, _ = _fixture_repo(Path(tmp) / checkout, initial_lock=b"same\n")
                log = root / "docker.log"
                result = _run_script(
                    root,
                    "check",
                    _selector_env("runner_one", "cpu_test")
                    | {"FAKE_LOCK": "same\n", "FAKE_DOCKER_LOG": str(log)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                invocation_projects = {
                    line.split(" -p ", 1)[1].split(" ", 1)[0]
                    for line in log.read_text(encoding="utf-8").splitlines()
                }
                self.assertEqual(len(invocation_projects), 1)
                projects.extend(invocation_projects)
            self.assertEqual(len(set(projects)), 2)


def _declarations() -> list[Path]:
    return sorted(
        path / "runner"
        for path in MODELS_ROOT.iterdir()
        if path.is_dir() and not path.is_symlink() and (path / "runner").is_dir()
    )


def _assert_target_posture(
    case: unittest.TestCase,
    target_root: Path,
    runner: str,
    target: str,
) -> None:
    required = {"Dockerfile.lock", "Dockerfile.lock.dockerignore", "requirements.lock"}
    case.assertLessEqual(required, {path.name for path in target_root.iterdir()})
    case.assertTrue(all(not (target_root / name).is_symlink() for name in required))

    dockerfile = (target_root / "Dockerfile.lock").read_text(encoding="utf-8")
    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    case.assertTrue(from_lines)
    case.assertTrue(all("@sha256:" in line for line in from_lines))
    for required_flag in (
        '"--python-platform"',
        '"--only-binary", ":all:"',
        '"--no-python-downloads"',
        '"--emit-index-url"',
    ):
        case.assertIn(required_flag, dockerfile)
    case.assertIn(
        "COPY --chmod=0555 containers/runner-lock/seed-and-compile.sh "
        "/usr/local/bin/runner-lock-compile",
        dockerfile,
    )
    base_python = re.search(
        r"^FROM [^ ]*/python:([0-9]+\.[0-9]+\.[0-9]+)-",
        dockerfile,
        re.MULTILINE,
    )
    requested_python = re.search(
        r'"--python-version", "([0-9]+\.[0-9]+\.[0-9]+)"',
        dockerfile,
    )
    case.assertIsNotNone(base_python)
    case.assertIsNotNone(requested_python)
    case.assertEqual(base_python.group(1), requested_python.group(1))
    case.assertEqual(
        (target_root / "Dockerfile.lock.dockerignore").read_text(encoding="ascii"),
        "*\n"
        "!containers/\n"
        "containers/*\n"
        "!containers/runner-lock/\n"
        "containers/runner-lock/*\n"
        "!containers/runner-lock/seed-and-compile.sh\n",
    )

    lock_text = (target_root / "requirements.lock").read_text(encoding="utf-8")
    entrypoints = [
        line.removeprefix("ENTRYPOINT ")
        for line in dockerfile.splitlines()
        if line.startswith("ENTRYPOINT ")
    ]
    case.assertEqual(len(entrypoints), 1)
    renderer_arguments = json.loads(entrypoints[0])
    case.assertIsInstance(renderer_arguments, list)
    case.assertTrue(all(type(argument) is str for argument in renderer_arguments))
    case.assertEqual(renderer_arguments.count("--index-url"), 1)
    renderer_sources = []
    for index, argument in enumerate(renderer_arguments):
        if argument not in ("--index-url", "--extra-index-url", "--find-links"):
            continue
        case.assertLess(index + 1, len(renderer_arguments))
        renderer_sources.append(f"{argument} {renderer_arguments[index + 1]}")
    lock_sources = [
        line
        for line in lock_text.splitlines()
        if SOURCE_DIRECTIVE_RE.fullmatch(line)
    ]
    case.assertEqual(lock_sources, renderer_sources)
    case.assertEqual(
        lock_text.splitlines()[2 : 2 + len(renderer_sources)],
        renderer_sources,
    )
    case.assertEqual(lock_text.splitlines()[2 + len(renderer_sources)], "")
    case.assertNotIn("--no-emit-index-url", dockerfile)
    case.assertEqual(
        lock_text.splitlines()[1],
        f"#    make runner/lock/write RUNNER={runner} TARGET={target}",
    )


def _assert_runner_posture(
    case: unittest.TestCase,
    runner_root: Path,
    runner: str,
) -> None:
    dockerfile_path = runner_root / "Dockerfile.runner"
    case.assertTrue(dockerfile_path.is_file())
    case.assertFalse(dockerfile_path.is_symlink())
    dockerfile = dockerfile_path.read_text(encoding="utf-8")
    case.assertEqual(dockerfile.count("ARG RUNNER_TARGET"), 1)
    case.assertEqual(
        dockerfile.count(
            f"COPY models/{runner}/runner/targets/"
            "${RUNNER_TARGET}/requirements.lock /tmp/requirements.lock"
        ),
        1,
    )
    case.assertNotRegex(dockerfile, r"--(?:extra-)?index-url")
    case.assertFalse(
        any((runner_root / "targets").glob("*/Dockerfile.runner*")),
        "target runtime Dockerfiles duplicate the runner-wide image mechanics",
    )
    # Other runner technologies need not use uv. Those that do must retain
    # the common installer cache without changing their selected lock policy.
    if "uv pip install" in dockerfile:
        _assert_shared_uv_cache(case, dockerfile)


def _assert_shared_uv_cache(case: unittest.TestCase, dockerfile: str) -> None:
    """Check shared uv cache declarations, not each runner's installer policy."""

    mounts = [
        mount for mount in re.findall(r"--mount=type=cache,[^\s\\]+", dockerfile)
        if "target=/root/.cache/uv" in mount.split(",")
    ]
    case.assertEqual(mounts, [
        "--mount=type=cache,id=magnet-deploy-e01-runner-uv,"
        "target=/root/.cache/uv,sharing=locked",
    ])
    case.assertIn("UV_LINK_MODE=copy", dockerfile)


def _fixture_repo(root: Path, *, initial_lock: bytes) -> tuple[Path, Path]:
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(REVIEWED_ROOT / "scripts/runner-lock.sh", root / "scripts/runner-lock.sh")
    shutil.copy2(
        REVIEWED_ROOT / "scripts/operator-input.sh",
        root / "scripts/operator-input.sh",
    )
    compiler = root / "containers/runner-lock/seed-and-compile.sh"
    compiler.parent.mkdir(parents=True)
    shutil.copy2(
        REVIEWED_ROOT / "containers/runner-lock/seed-and-compile.sh",
        compiler,
    )
    (root / "provider-core-install.lock").write_text("certifi==2026.10.23\n", encoding="ascii")
    (root / "compose").mkdir()
    (root / "compose/runner-lock.yml").write_text("services: {}\n", encoding="utf-8")
    runner_root = root / "models/runner_one/runner"
    target_root = runner_root / "targets/cpu_test"
    target_root.mkdir(parents=True)
    (runner_root / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0'\n", encoding="utf-8")
    (target_root / "Dockerfile.lock").write_text("FROM example.invalid@sha256:" + ("0" * 64) + "\n", encoding="ascii")
    (target_root / "Dockerfile.lock.dockerignore").write_text("*\n", encoding="ascii")
    lock = target_root / "requirements.lock"
    lock.write_bytes(_fixture_lock(initial_lock))

    return root, lock


def _copy_inventory_script(root: Path) -> None:
    script = root / "scripts/list-runner-targets.sh"
    script.parent.mkdir(parents=True)
    shutil.copy2(RUNNER_LIST, script)


def _write_inventory_declaration(
    root: Path,
    runner: str,
    targets: tuple[str, ...],
) -> None:
    runner_root = root / "models" / runner / "runner"
    (runner_root / "targets").mkdir(parents=True)
    (runner_root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    for target in targets:
        target_root = runner_root / "targets" / target
        target_root.mkdir()
        (target_root / "Dockerfile.lock").write_text("FROM example.invalid\n", encoding="ascii")
        (target_root / "Dockerfile.lock.dockerignore").write_text("*\n", encoding="ascii")


def _run_inventory(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(root / "scripts/list-runner-targets.sh")],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _fixture_lock(body: bytes) -> bytes:
    return (
        b"# This file was autogenerated by the fixture:\n"
        b"#    make runner/lock/write RUNNER=runner_one TARGET=cpu_test\n"
        + body
    )


def _selector_env(runner: str, target: str) -> dict[str, str]:
    return {
        "RUNNER_INPUT": runner,
        "TARGET_INPUT": target,
        "RUNNER_INPUT_ORIGIN": "command line",
        "TARGET_INPUT_ORIGIN": "command line",
    }


def _run_script(root: Path, action: str, additions: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(additions)
    fake_docker = Path("/test-tools/docker")
    if fake_docker.is_file():
        env["PATH"] = f"{fake_docker.parent}:{env['PATH']}"
    return subprocess.run(
        ["bash", str(root / "scripts/runner-lock.sh"), action],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        # Missing-input cases exercise the noninteractive contract. Detaching
        # prevents a parent test runner's terminal from becoming hidden input.
        start_new_session=True,
        text=True,
    )


def _exact_requirement(value: str) -> tuple[str, str]:
    name, separator, version = value.partition("==")
    if not separator or not name or not version or any(char in version for char in "<>=!~;[] "):
        raise AssertionError(f"runner requirement must be one exact pin: {value}")
    return name.casefold().replace("_", "-"), version


def _locked_requirements(path: Path) -> dict[str, str]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
    locked: dict[str, str] = {}
    index = 0
    while index < len(lines):
        if SOURCE_DIRECTIVE_RE.fullmatch(lines[index]):
            index += 1
            continue
        match = PIN_RE.fullmatch(lines[index])
        if match is None:
            raise AssertionError(f"expected exact requirement pin: {lines[index]}")
        name = match.group(1).casefold().replace("_", "-")
        if name in locked:
            raise AssertionError(f"duplicate locked requirement: {name}")
        locked[name] = match.group(2)
        index += 1
        first_hash = index
        while index < len(lines) and HASH_RE.fullmatch(lines[index]):
            index += 1
        if index == first_hash:
            raise AssertionError(f"locked requirement has no hashes: {name}")
    return locked


if __name__ == "__main__":
    unittest.main()
