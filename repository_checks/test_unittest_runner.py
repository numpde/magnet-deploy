from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import run_unittest


class UnittestRunnerTests(unittest.TestCase):
    def test_empty_discovery_is_failure(self) -> None:
        with TemporaryDirectory() as directory:
            exit_code = run_unittest.run(
                start_directory=Path(directory),
                pattern="test_*.py",
            )

        self.assertEqual(exit_code, 2)


if __name__ == "__main__":
    unittest.main()
