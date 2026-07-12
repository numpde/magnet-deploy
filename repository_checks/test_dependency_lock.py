from __future__ import annotations

from pathlib import Path
import re
import tomllib
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s\\]+) \\$", re.ASCII)
HASH_RE = re.compile(r"^    --hash=sha256:[0-9a-f]{64}$", re.ASCII)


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
    if len(significant) % 2:
        raise AssertionError("requirements.lock entries must be pin/hash pairs")

    locked: set[tuple[str, str]] = set()
    for index in range(0, len(significant), 2):
        pin_match = PIN_RE.fullmatch(significant[index])
        if pin_match is None or HASH_RE.fullmatch(significant[index + 1]) is None:
            raise AssertionError("requirements.lock must contain exact pins and hashes")
        identity = (
            pin_match.group(1).casefold().replace("_", "-"),
            pin_match.group(2),
        )
        if identity in locked:
            raise AssertionError(f"duplicate locked requirement: {identity[0]}")
        locked.add(identity)
    return locked


if __name__ == "__main__":
    unittest.main()
