from __future__ import annotations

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
RUNNER_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
TARGET_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
PIN_RE = re.compile(r"^([a-z0-9][a-z0-9.-]*)==([^\s\\]+) \\$")
HASH_RE = re.compile(r"^    --hash=sha256:[0-9a-f]{64}( \\)?$")


class RunnerDeclarationTests(unittest.TestCase):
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
            self.assertEqual(lock.read_bytes(), b"old\n")

            written = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK": "old", "FAKE_LOCK": "new\n"},
            )
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(lock.read_bytes(), b"new\n")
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
            self.assertEqual(lock.read_bytes(), b"new\n")
            self.assertEqual(list(lock.parent.glob(".requirements.lock.tmp.*")), [])

            cleanup_failure = _run_script(
                root,
                "check",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {
                    "FAKE_EXPECT_LOCK": "new",
                    "FAKE_LOCK": "new\n",
                    "FAKE_DOCKER_DOWN_STATUS": "9",
                },
            )
            self.assertEqual(cleanup_failure.returncode, 1)
            self.assertIn("runner lock cleanup failed", cleanup_failure.stderr)
            self.assertEqual(lock.read_bytes(), b"new\n")

            lock.unlink()
            fresh_write = _run_script(
                root,
                "write",
                _selector_env("runner_one", "cpu_test")
                | fake
                | {"FAKE_EXPECT_LOCK_ABSENT": "1", "FAKE_LOCK": "fresh\n"},
            )
            self.assertEqual(fresh_write.returncode, 0, fresh_write.stderr)
            self.assertEqual(lock.read_bytes(), b"fresh\n")

            operations = [
                "down" if " down --remove-orphans" in line else "run"
                for line in log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(operations, ["run", "down"] * 5)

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
    ):
        case.assertIn(required_flag, dockerfile)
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
        "*\n",
    )

    lock_text = (target_root / "requirements.lock").read_text(encoding="utf-8")
    case.assertNotIn("--index-url", lock_text)
    case.assertEqual(
        lock_text.splitlines()[1],
        f"#    make runner/lock/write RUNNER={runner} TARGET={target}",
    )


def _fixture_repo(root: Path, *, initial_lock: bytes) -> tuple[Path, Path]:
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(REVIEWED_ROOT / "scripts/runner-lock.sh", root / "scripts/runner-lock.sh")
    (root / "compose").mkdir()
    (root / "compose/runner-lock.yml").write_text("services: {}\n", encoding="utf-8")
    runner_root = root / "models/runner_one/runner"
    target_root = runner_root / "targets/cpu_test"
    target_root.mkdir(parents=True)
    (runner_root / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0'\n", encoding="utf-8")
    (target_root / "Dockerfile.lock").write_text("FROM example.invalid@sha256:" + ("0" * 64) + "\n", encoding="ascii")
    (target_root / "Dockerfile.lock.dockerignore").write_text("*\n", encoding="ascii")
    lock = target_root / "requirements.lock"
    lock.write_bytes(initial_lock)

    return root, lock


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
