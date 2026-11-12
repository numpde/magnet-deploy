"""Require pinned external bases while allowing reuse of prior named stages.

Runner declarations use FROM image [AS stage]. Other FROM forms require an
explicit checker update rather than bypassing the external-image pin rule.
Logical instructions support default backslash continuations; heredocs and
alternate escape directives are rejected before their bodies can declare stages.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from pathlib import Path
import re
import sys


_PINNED_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}")
_STAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")
_ESCAPE_DIRECTIVE = re.compile(r"#\s*escape\s*=\s*(.*?)\s*$", re.IGNORECASE)


def _instructions(dockerfile: Path) -> Iterator[tuple[int, str]]:
    """Keep continued instruction bodies from declaring apparent new stages."""

    pending = ""
    start = None
    for number, physical in enumerate(dockerfile.read_text(encoding="utf-8-sig").split("\n"), 1):
        line = physical.strip()
        if line.startswith("#"):
            directive = _ESCAPE_DIRECTIVE.fullmatch(line)
            if directive is not None and directive.group(1) != "\\":
                raise ValueError(
                    f"Cannot verify runner bases at {dockerfile}:{number}: "
                    "non-default escape directives are unsupported; use backslash continuations."
                )
            continue
        if not line:
            continue
        if start is None:
            start = number
        pending += line
        if line.endswith("\\\\"):
            raise ValueError(
                f"Cannot verify runner bases at {dockerfile}:{number}: "
                "repeated trailing escapes are unsupported."
            )
        if line.endswith("\\"):
            pending = pending[:-1]
            continue
        if "<<" in pending:
            raise ValueError(
                f"Cannot verify runner bases at {dockerfile}:{start}: "
                "heredoc syntax is unsupported."
            )
        yield start, pending
        pending = ""
        start = None
    if start is not None:
        raise ValueError(
            f"Cannot verify runner bases at {dockerfile}:{start}: unfinished continuation."
        )


def check_bases(dockerfile: Path) -> None:
    stages: set[str] = set()
    found_from = False
    for number, line in _instructions(dockerfile):
        fields = line.split()
        if not fields or fields[0].upper() != "FROM":
            continue
        found_from = True
        location = f"{dockerfile}:{number}"
        if (len(fields) not in (2, 4)
                or (len(fields) == 4 and
                    (fields[2].upper() != "AS" or not _STAGE_NAME.fullmatch(fields[3])))):
            raise ValueError(
                f"Cannot verify runner base at {location}: unsupported FROM form; "
                "use FROM image [AS stage]."
            )
        base = fields[1]
        if base not in stages and not _PINNED_IMAGE.fullmatch(base):
            raise ValueError(
                f"Cannot verify runner base at {location}: {base = !r} must reference "
                "a prior named stage or an external image pinned with @sha256: "
                "followed by 64 lowercase hexadecimal digits."
            )
        if len(fields) == 4:
            stages.add(fields[3])
    if not found_from:
        raise ValueError(f"Cannot verify runner bases in {dockerfile}: no FROM declaration was found.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dockerfile", type=Path)
    arguments = parser.parse_args()
    try:
        check_bases(arguments.dockerfile)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
