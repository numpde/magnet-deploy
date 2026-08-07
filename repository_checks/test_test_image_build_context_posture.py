"""Keep the deny-by-default test-image context aligned with reviewed COPYs."""

from __future__ import annotations

from pathlib import Path
import shlex
import unittest


_ROOT = Path("/reviewed-root")
_DOCKERFILE = _ROOT / "containers" / "test" / "Dockerfile"
_DOCKERIGNORE = _ROOT / ".dockerignore"
_E01_CLOSURE_SOURCE = "models/e_01_jvae_nmrexp/render_magnet_closure.sh"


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
        ignore_lines = _dockerignore_lines(dockerignore)
        admitted_scripts = {
            line[1:]
            for line in ignore_lines
            if line.startswith("!scripts/") and line != "!scripts/"
        }

        self.assertIn("*", ignore_lines)
        self.assertIn("!scripts/", ignore_lines)
        self.assertIn("scripts/*", ignore_lines)
        self.assertTrue(copied_scripts)

        missing = sorted(copied_scripts - admitted_scripts)
        excess = sorted(admitted_scripts - copied_scripts)
        if missing or excess:
            details = [
                "Test-image script build context is inconsistent.",
                "containers/test/Dockerfile and .dockerignore must name the same explicit scripts.",
            ]
            if missing:
                details.extend(
                    [
                        "",
                        "Dockerfile copies scripts that .dockerignore excludes:",
                        *[f"  {path}" for path in missing],
                        "Add the matching !scripts/... entries to .dockerignore.",
                    ]
                )
            if excess:
                details.extend(
                    [
                        "",
                        ".dockerignore admits scripts that the test Dockerfile does not copy:",
                        *[f"  {path}" for path in excess],
                        "Remove the stale allowlist entries or add the intended Dockerfile COPY.",
                    ]
                )
            self.fail("\n".join(details))

    def test_operator_git_posture_source_is_admitted_with_models(self) -> None:
        dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
        ignore_lines = _dockerignore_lines(
            _DOCKERIGNORE.read_text(encoding="utf-8")
        )
        copied_sources = {
            source
            for instruction in _dockerfile_instructions(dockerfile)
            if instruction.startswith("COPY ")
            for source in _copy_sources(instruction)
        }

        self.assertIn("models", copied_sources)
        admission = f"!{_E01_CLOSURE_SOURCE}"
        if admission not in ignore_lines:
            self.fail(
                "Operator-Git posture source is excluded from the test-image context.\n"
                f"  required source: {_E01_CLOSURE_SOURCE}\n"
                f"Add this reviewed allowlist entry to .dockerignore:\n  {admission}"
            )


def _dockerignore_lines(source: str) -> set[str]:
    return {
        line.strip()
        for line in source.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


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
