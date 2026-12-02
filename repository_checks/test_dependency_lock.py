from __future__ import annotations

import os
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import tempfile
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
TEST_ROOT = Path(__file__).parent


class DependencyLockTests(unittest.TestCase):
    def test_setup_refusal_is_terminal_and_publication_receipt_failure_stays_unresolved(self):
        for after_publication in (False, True):
            with self.subTest(after_publication=after_publication), tempfile.TemporaryDirectory() as temporary:
                root, lock = _fixture_repo(Path(temporary))
                environment = {"FAKE_LOCK": "new\n"}
                if after_publication:
                    environment["BASH_FUNC_python3%%"] = (
                        '() { if [[ "$2" == */make/bootstrap/acquisition/tools/work.py && "$5" == complete ]]; then return 19; fi; '
                        'command python3 "$@"; }'
                    )
                else:
                    environment["BASH_FUNC_stat%%"] = (
                        '() { if [[ "$2" == %d && "$4" == "$PWD/tmp/"* ]]; then printf "999\\n"; '
                        'else command stat "$@"; fi; }'
                    )
                result = _run_lock(root, "write", **environment)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n" if after_publication else b"old\n"))
                self.assertEqual(len(list((root / "tmp").glob("*.in-progress"))), int(after_publication))
                self.assertEqual(len(list((root / "tmp").glob("*.failed"))), int(not after_publication))

    def test_write_publishes_only_after_successful_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp))
            _assert_successful_write(self, root, lock)
            _assert_cleanup_blocks_publication(self, root, lock)
            _assert_drift_blocks_publication(self, root, lock)

    def test_rejects_base_only_sdk_intent_before_resolving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp))
            project = root / "pyproject.toml"
            project.write_text(project.read_text().replace("provider-core[api]==", "provider-core=="))
            requirements = root / "captured-requirements.in"
            result = _run_lock(
                root, "write", FAKE_LOCK="must-not-publish\n",
                FAKE_REQUIREMENTS_CAPTURE=str(requirements),
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"old\n"))
            self.assertFalse(requirements.exists())

    def test_restrictive_umask_and_oversized_output_preserve_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp))
            result = _run_lock(
                root, "write", FAKE_REQUIRE_PUBLIC_LOCK_INPUTS="1", TEST_RESTRICT_UMASK="1",
                FAKE_LOCK_BYTES="16785409",
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("lock renderer exceeded", result.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"old\n"))


def _fixture_repo(root: Path) -> tuple[Path, Path]:
    shutil.copytree(
        TEST_ROOT / "fixtures/dependency-lock",
        root,
        dirs_exist_ok=True,
    )
    (root / "scripts").mkdir()
    (root / "dependencies").mkdir()
    shutil.copy2(
        REVIEWED_ROOT / "scripts/dependency-lock.sh",
        root / "scripts/dependency-lock.sh",
    )
    shutil.copy2(
        REVIEWED_ROOT / "scripts/toml-to-bash.py",
        root / "scripts/toml-to-bash.py",
    )
    for filename in ("dependencies/provider-core-release.json", "dependencies/provider-core-api.lock",
                     "dependencies/provider-core-native.lock"):
        shutil.copy2(REVIEWED_ROOT / filename, root / filename)
    shutil.copy2(REVIEWED_ROOT / "scripts/stage-wheels.py", root / "scripts/stage-wheels.py")
    shutil.copy2(REVIEWED_ROOT / "containers/lock/seed-and-compile.sh", root / "containers/lock/seed-and-compile.sh")
    release = runpy.run_path(str(root / "scripts/stage-wheels.py"))["read_release"](
        root / "dependencies/provider-core-release.json",
    )
    version = release["version"]
    project = root / "pyproject.toml"
    project.write_text(project.read_text().replace(
        'dependencies = ["core-only==1"]',
        f'dependencies = ["core-only==1", "provider-core[api]=={version}"]',
    ))
    lock = root / "requirements.lock"
    lock.write_bytes(_fixture_lock(b"old\n"))
    (root / "make").mkdir(exist_ok=True)
    (root / 'make/bootstrap/acquisition/tools/work.py').parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REVIEWED_ROOT / "make/bootstrap/acquisition/tools/work.py", root / "make/bootstrap/acquisition/tools/work.py")
    return root, lock


def _assert_successful_write(
    case: unittest.TestCase,
    root: Path,
    lock: Path,
) -> None:
    requirements = root / "captured-requirements.in"
    written = _run_lock(
        root,
        "write",
        FAKE_LOCK="new\n",
        FAKE_EXPECT_PROVIDER_LOCK="old",
        FAKE_REQUIREMENTS_CAPTURE=str(requirements),
    )
    case.assertEqual(written.returncode, 0, written.stderr)
    case.assertEqual(
        requirements.read_text(encoding="utf-8"),
        "binding-only==2\ncore-only==1\nsetuptools==79.0.1\n",
    )
    case.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))
    case.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
    case.assertEqual(list(root.glob(".requirements.lock.tmp.*")), [])


def _assert_cleanup_blocks_publication(
    case: unittest.TestCase,
    root: Path,
    lock: Path,
) -> None:
    result = _run_lock(
        root,
        "write",
        FAKE_LOCK="must-not-publish\n",
        FAKE_DOCKER_DOWN_STATUS="9",
    )
    case.assertEqual(result.returncode, 2)
    case.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))


def _assert_drift_blocks_publication(
    case: unittest.TestCase,
    root: Path,
    lock: Path,
) -> None:
    result = _run_lock(
        root,
        "write",
        FAKE_LOCK="must-not-publish\n",
        FAKE_MUTATE_PATH=str(root / "pyproject.toml"),
    )
    case.assertEqual(result.returncode, 2)
    case.assertIn("input changed during resolution", result.stderr)
    case.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))


def _fixture_lock(body: bytes) -> bytes:
    return (
        b"# This file was autogenerated by the fixture:\n"
        b"#    make provider/lock/write\n"
        + body
    )


def _run_lock(
    root: Path,
    action: str,
    **additions: str,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(additions)
    env["DOCKER_HOST"] = "unix:///fixture.sock"
    env["BASH_FUNC_git%%"] = '() { [[ "$1" == -C && "$3 $4" == "rev-parse HEAD" ]] || return 90; printf "%040d\\n" 1; }'
    fake_docker = Path("/test-tools/docker")
    if fake_docker.is_file():
        env["PATH"] = f"{fake_docker.parent}:{env['PATH']}"
    return subprocess.run(
        ["bash", str(root / "scripts/dependency-lock.sh"), action],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        preexec_fn=(lambda: os.umask(0o077)) if additions.get("TEST_RESTRICT_UMASK") else None,
    )


if __name__ == "__main__":
    unittest.main()
