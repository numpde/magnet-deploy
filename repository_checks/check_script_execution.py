"""Check Git-mode and interpreter contracts at repository launcher boundaries.

Runs on the host before Docker-backed checks. Git's index is the authority for
committed executable bits; a shebang alone does not make a script executable.
"""

from __future__ import annotations

from pathlib import Path
import re
import stat
import subprocess
import sys
from collections.abc import Mapping


_SCRIPT_REFERENCE = re.compile(
    r"(?<![\w./-])(?:\./)?((?:scripts|repository_checks|models)/[\w./-]+\.(?:sh|py))(?![\w./-])"
)
_INTERPRETER = re.compile(
    r"(?<![\w-])(bash|sh|python(?:3(?:\.\d+)?)?|source|\.)\s+(?:-[\w-]+\s+)*$"
)
_DATA_COMMAND = re.compile(r"(?<![\w-])(cp|cmp|diff|cat|test|stat|grep|chmod)\s+$")


def make_launcher_errors(source: str, modes: Mapping[str, str]) -> list[str]:
    """Reject direct Make invocations of tracked scripts without +x."""
    errors = []
    for number, line in enumerate(source.splitlines(), 1):
        if not line.startswith("\t") and "$(shell " not in line:
            continue
        if line.lstrip().startswith("#"):
            continue
        for match in _SCRIPT_REFERENCE.finditer(line):
            path = match.group(1)
            prefix = re.split(r";|&&|\|\|", line[:match.start()])[-1]
            interpreter = _INTERPRETER.search(prefix)
            if interpreter:
                command = interpreter.group(1)
                if (path.endswith(".py") and not command.startswith("python")) or (
                    path.endswith(".sh") and command.startswith("python")
                ):
                    errors.append(f"Makefile:{number}: {command} cannot interpret {path}")
                continue
            if _DATA_COMMAND.search(prefix):
                continue
            mode = modes.get(path)
            if mode is None:
                errors.append(f"Makefile:{number}: referenced script is not tracked: {path}")
            elif mode != "100755":
                errors.append(
                    f"Makefile:{number}: {path} has Git mode {mode}, but Make invokes it directly; "
                    "use an interpreter or commit its executable bit"
                )
    return errors


def _tracked_modes(root: Path) -> dict[str, str]:
    rows = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=root)
    modes = {}
    for record in rows.split(b"\0"):
        if not record:
            continue
        heading, raw_path = record.split(b"\t", 1)
        mode, _object_id, stage = heading.split()
        if stage != b"0":
            raise ValueError("Script execution admission requires an unconflicted Git index")
        path = raw_path.decode("utf-8")
        modes[path] = mode.decode("ascii")
    return modes


def _script_errors(root: Path, modes: Mapping[str, str]) -> list[str]:
    errors = []
    for relative, mode in sorted(modes.items()):
        # Imported libraries have the release owner's syntax and modes. The
        # pinned source verifier admits that immutable bundle as a whole.
        if relative.startswith("make/bootstrap/acquisition/"):
            continue
        if not relative.endswith(".sh"):
            continue
        path = root / relative
        if mode not in {"100644", "100755"} or path.is_symlink() or not path.is_file():
            errors.append(f"{relative}: expected a regular, tracked shell script")
            continue
        if (bool(path.stat().st_mode & stat.S_IXUSR) != (mode == "100755")):
            errors.append(f"{relative}: checkout execute permission differs from Git mode {mode}")
        with path.open("rb") as stream:
            header = stream.readline().strip()
        if header in (b"#!/bin/sh", b"#!/usr/bin/env sh"):
            shell = "sh"
        elif header in (b"#!/bin/bash", b"#!/usr/bin/env bash"):
            shell = "bash"
        else:
            errors.append(f"{relative}: missing or unsupported shell shebang")
            continue
        result = subprocess.run([shell, "-n", str(path)], cwd=root, capture_output=True, timeout=10, check=False)
        if result.returncode:
            errors.append(f"{relative}: {shell} syntax check failed (exit {result.returncode})")
    return errors


def _runner_entrypoint_errors(root: Path, modes: Mapping[str, str]) -> list[str]:
    """The model build makes all files read-only; runners need a later +x."""
    errors = []
    for dockerfile in sorted(root.glob("models/*/runner/Dockerfile.runner")):
        source = dockerfile.read_text(encoding="utf-8")
        relative = dockerfile.relative_to(root)
        for role, name in (("ENTRYPOINT", "runner-entrypoint.sh"), ("CMD", "serve.sh")):
            path = dockerfile.parent / name
            mode = modes.get(path.relative_to(root).as_posix())
            if mode != "100755":
                errors.append(f"{relative}: {role} shell script {name} requires Git mode 100755")
            # The reviewable build command must restore +x after the blanket
            # chmod 0444. A COPY reference is not sufficient evidence.
            if not re.search(rf'^{role} \["/opt/[^"/]+/runner/{re.escape(name)}"\]$', source, re.MULTILINE):
                errors.append(f"{relative}: missing explicit {role} of {name}")
            read_only = source.rfind("chmod 0444")
            grants = re.finditer(r"\bchmod\s+0?555\s+([^\n]+)", source)
            if not any(grant.start() > read_only and f"runner/{name}" in grant.group(1)
                       for grant in grants):
                errors.append(f"{relative}: {role} script {name} is not made executable after read-only chmod")
    return errors


def check(root: Path) -> list[str]:
    modes = _tracked_modes(root)
    return [
        *make_launcher_errors((root / "Makefile").read_text(encoding="utf-8"), modes),
        *_script_errors(root, modes),
        *_runner_entrypoint_errors(root, modes),
    ]


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    try:
        errors = check(root)
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Cannot check repository script execution: {error}", file=sys.stderr)
        return 2
    if errors:
        print("Repository script execution contract failed:", file=sys.stderr)
        for error in errors:
            print(f"  {error}", file=sys.stderr)
        return 2
    print("Repository script modes, Make launchers and runner entrypoints are consistent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
