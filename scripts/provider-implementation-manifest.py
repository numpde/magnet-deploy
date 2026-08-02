#!/usr/bin/env python3
"""Read one closed provider implementation deployment manifest."""

from pathlib import Path
import re
import sys
import tomllib


_IMPLEMENTATION_REF = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_RUNNER_REF = re.compile(r"[a-z0-9][a-z0-9_]{0,127}")


def read_manifest(path: Path) -> tuple[str, str]:
    with path.open("rb") as stream:
        document = tomllib.load(stream)
    if "implementation_ref" not in document or set(document) - {
        "implementation_ref",
        "runner_ref",
    }:
        raise ValueError("expected only implementation_ref and optional runner_ref")
    implementation_ref = document["implementation_ref"]
    runner_ref = document.get("runner_ref", "")
    if type(implementation_ref) is not str or not implementation_ref:
        raise TypeError("implementation_ref must be one nonempty string")
    if type(runner_ref) is not str or (
        "runner_ref" in document and not runner_ref
    ):
        raise TypeError("runner_ref must be one nonempty string when present")
    if len(implementation_ref) > 128 or not _IMPLEMENTATION_REF.fullmatch(
        implementation_ref
    ):
        raise ValueError("implementation_ref must be bounded lower-snake")
    if runner_ref and not _RUNNER_REF.fullmatch(runner_ref):
        raise ValueError("runner_ref must be a bounded lower-snake key")
    return implementation_ref, runner_ref


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: provider-implementation-manifest.py FILE", file=sys.stderr)
        return 2
    try:
        implementation_ref, runner_ref = read_manifest(Path(sys.argv[1]))
    except (OSError, TypeError, ValueError) as error:
        print(f"Cannot read implementation manifest {sys.argv[1]}: {error}", file=sys.stderr)
        return 2
    print(f"implementation_ref={implementation_ref}")
    print(f"runner_ref={runner_ref}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
