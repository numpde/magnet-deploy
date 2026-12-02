"""Run unittest discovery while rejecting an empty proof lane."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import unittest


def run(*, start_directory: Path, pattern: str) -> int:
    if start_directory == Path("/test-suites/repository"):
        # Host checks use the reviewed checkout namespace; installed scientific suites stay isolated.
        sys.path.insert(0, "/reviewed-root")
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(start_directory),
        pattern=pattern,
        top_level_dir=str(start_directory),
    )
    if suite.countTestCases() == 0:
        print(
            f"no tests discovered under {start_directory}",
            file=sys.stderr,
        )
        return 2
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("start_directory", type=Path)
    parser.add_argument("--pattern", default="test_*.py")
    args = parser.parse_args()
    return run(start_directory=args.start_directory, pattern=args.pattern)


if __name__ == "__main__":
    raise SystemExit(main())
