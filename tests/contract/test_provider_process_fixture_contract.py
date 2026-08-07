"""Keep the production-image provider proof on the current lifecycle contract."""

from __future__ import annotations

from pathlib import Path
import runpy
import threading
from types import SimpleNamespace
import unittest

from magnet_provider.attempt_read import parse_attempt_read_response
from magnet_provider.canonical_json import canonical_json_bytes


_FIXTURE_PATH = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/provider/proof/"
    "provider_process_fixture.py"
)
_FIRST_PROGRESS_FAILURE = "first_progress_not_observed_after_attempt_snapshot"


class ProviderProcessFixtureContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = runpy.run_path(str(_FIXTURE_PATH))

    def test_authored_attempt_snapshot_is_current_and_self_validating(self) -> None:
        document = self.fixture["_attempt_snapshot_document"]()
        snapshot = parse_attempt_read_response(
            canonical_json_bytes(document),
            expected_execution_attempt_ref=self.fixture[
                "_EXECUTION_ATTEMPT_REF"
            ],
            expected_job_ref=self.fixture["_JOB_REF"],
        )

        self.assertEqual(snapshot.attempt_state, "in_progress")
        self.assertEqual(snapshot.job_state, "open")

    def test_missing_first_progress_fails_the_fixture_promptly(self) -> None:
        failures: list[str] = []
        server = SimpleNamespace(
            _first_progress_observed=threading.Event(),
            _observation_lock=threading.Lock(),
            failure=None,
            completed=False,
            fail=failures.append,
        )

        self.fixture["_ServerAServer"]._require_first_progress(
            server,
            timeout_seconds=0,
        )

        self.assertEqual(failures, [_FIRST_PROGRESS_FAILURE])

    def test_observed_first_progress_satisfies_the_fixture_deadline(self) -> None:
        failures: list[str] = []
        progress = threading.Event()
        progress.set()
        server = SimpleNamespace(
            _first_progress_observed=progress,
            _observation_lock=threading.Lock(),
            failure=None,
            completed=False,
            fail=failures.append,
        )

        self.fixture["_ServerAServer"]._require_first_progress(
            server,
            timeout_seconds=0,
        )

        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
