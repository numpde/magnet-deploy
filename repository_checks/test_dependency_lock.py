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
PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s\\]+) \\$", re.ASCII)
HASH_RE = re.compile(
    r"^    --hash=sha256:[0-9a-f]{64}( \\)?$",
    re.ASCII,
)


class DependencyLockTests(unittest.TestCase):
    def test_build_requirement_and_compile_group_are_one_fact(self) -> None:
        project = _project()
        self.assertEqual(
            project["build-system"]["requires"],
            project["dependency-groups"]["build"],
        )

    def test_every_declared_requirement_is_pinned_and_hashed(self) -> None:
        project = _project()
        declared = {
            _exact_requirement(requirement)
            for requirement in (
                *project["project"]["dependencies"],
                *project["dependency-groups"]["build"],
            )
        }
        locked = _locked_requirements(REVIEWED_ROOT / "requirements.lock")

        self.assertLessEqual(declared, locked)

    def test_write_publishes_only_after_successful_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, lock = _fixture_repo(Path(tmp))

            written = _run_lock(root, "write", FAKE_LOCK="new\n")
            self.assertEqual(written.returncode, 0, written.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
            self.assertEqual(list(root.glob(".requirements.lock.tmp.*")), [])

            cleanup_failure = _run_lock(
                root,
                "write",
                FAKE_LOCK="must-not-publish\n",
                FAKE_DOCKER_DOWN_STATUS="9",
            )
            self.assertEqual(cleanup_failure.returncode, 2)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))

            intent = root / "pyproject.toml"
            drift = _run_lock(
                root,
                "write",
                FAKE_LOCK="must-not-publish\n",
                FAKE_MUTATE_PATH=str(intent),
            )
            self.assertEqual(drift.returncode, 2)
            self.assertIn("input changed during resolution", drift.stderr)
            self.assertEqual(lock.read_bytes(), _fixture_lock(b"new\n"))


def _project() -> dict[str, object]:
    return tomllib.loads(
        (REVIEWED_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )


def _exact_requirement(requirement: str) -> tuple[str, str]:
    name, separator, version = requirement.partition("==")
    if not separator or not name or not version or any(
        marker in version for marker in "<>=!~;[] "
    ):
        raise AssertionError(
            f"requirement must be one exact unconditional pin: {requirement}"
        )
    return name.casefold().replace("_", "-"), version


def _locked_requirements(path: Path) -> set[tuple[str, str]]:
    significant = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    locked: set[tuple[str, str]] = set()
    index = 0
    while index < len(significant):
        pin_match = PIN_RE.fullmatch(significant[index])
        if pin_match is None:
            raise AssertionError("requirements.lock must contain exact pins and hashes")
        identity = (
            pin_match.group(1).casefold().replace("_", "-"),
            pin_match.group(2),
        )
        if identity in locked:
            raise AssertionError(f"duplicate locked requirement: {identity[0]}")
        locked.add(identity)
        index += 1

        hash_count = 0
        continuation = True
        while index < len(significant):
            hash_match = HASH_RE.fullmatch(significant[index])
            if hash_match is None:
                break
            if not continuation:
                raise AssertionError("only the final package hash may omit continuation")
            hash_count += 1
            continuation = hash_match.group(1) is not None
            index += 1
        if hash_count == 0 or continuation:
            raise AssertionError("each locked requirement needs one or more hashes")
    return locked


def _fixture_repo(root: Path) -> tuple[Path, Path]:
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(
        REVIEWED_ROOT / "scripts/dependency-lock.sh",
        root / "scripts/dependency-lock.sh",
    )
    (root / "compose").mkdir()
    (root / "compose/lock.yml").write_text("services: {}\n", encoding="utf-8")
    lock_container = root / "containers/lock"
    lock_container.mkdir(parents=True)
    (lock_container / "Dockerfile").write_text("FROM fixture\n", encoding="ascii")
    (lock_container / "Dockerfile.dockerignore").write_text("*\n", encoding="ascii")
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    lock = root / "requirements.lock"
    lock.write_bytes(_fixture_lock(b"old\n"))
    return root, lock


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
    )


if __name__ == "__main__":
    unittest.main()
