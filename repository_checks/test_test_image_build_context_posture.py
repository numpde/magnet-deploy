"""Keep the deny-by-default test-image script context aligned with Dockerfile COPYs."""

from __future__ import annotations

from pathlib import Path
import shlex
import unittest


_ROOT = Path("/reviewed-root")
_DOCKERFILE = _ROOT / "containers" / "test" / "Dockerfile"
_DOCKERIGNORE = _ROOT / ".dockerignore"


class TestImageBuildContextPostureTests(unittest.TestCase):
    def test_explicit_script_copies_match_dockerignore_allowlist(self) -> None:
        dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
        dockerignore = _DOCKERIGNORE.read_text(encoding="utf-8")

        copied_scripts = {
            source
            for instruction in _dockerfile_instructions(dockerfile)
            if instruction.startswith("COPY ")
            for source in _copy_sources(instruction)
            if source.startswith("scripts/")
        }
        ignore_lines = {
            line.strip()
            for line in dockerignore.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        admitted_scripts = {
            line[1:]
            for line in ignore_lines
            if line.startswith("!scripts/") and line != "!scripts/"
        }

        self.assertIn("*", ignore_lines)
        self.assertIn("!scripts/", ignore_lines)
        self.assertIn("scripts/*", ignore_lines)
        self.assertTrue(copied_scripts)
        self.assertEqual(admitted_scripts, copied_scripts)


def _dockerfile_instructions(source: str) -> tuple[str, ...]:
    instructions: list[str] = []
    pending = ""
    for raw_line in source.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            pending += stripped[:-1].rstrip() + " "
            continue
        instructions.append((pending + stripped).strip())
        pending = ""
    if pending:
        raise AssertionError("Dockerfile ends with an unterminated continuation")
    return tuple(instructions)


def _copy_sources(instruction: str) -> tuple[str, ...]:
    fields = shlex.split(instruction, posix=True)
    if not fields or fields[0] != "COPY":
        return ()
    arguments = fields[1:]
    while arguments and arguments[0].startswith("--"):
        arguments = arguments[1:]
    if len(arguments) < 2:
        raise AssertionError(f"unsupported COPY instruction: {instruction}")
    if arguments[0].startswith("["):
        raise AssertionError(f"JSON-form COPY is not admitted by this posture check: {instruction}")
    return tuple(arguments[:-1])


if __name__ == "__main__":
    unittest.main()
