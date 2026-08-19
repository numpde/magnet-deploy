"""Keep the production-image provider proof on the current lifecycle contract."""

from __future__ import annotations

from pathlib import Path
import runpy
import tempfile
import threading
from types import SimpleNamespace
import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
    parse_execution_attempt_inventory_page,
    render_execution_attempt_inventory_query,
)
from magnet_provider.job_feed import (
    JobFeedPage,
    parse_job_feed_page,
    render_job_feed_query,
)

_FIXTURE_PATH = Path(
    "/reviewed-root/products/default/provider/proof/"
    "provider_process_fixture.py"
)
_FIRST_PROGRESS_FAILURE = "first_progress_not_observed_after_attempt_snapshot"


class ProviderProcessFixtureContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = runpy.run_path(str(_FIXTURE_PATH))

    def test_authored_attempt_snapshot_is_current_and_self_validating(self) -> None:
        self.fixture["_attempt_snapshot_document"]()

    def test_fixture_configures_every_default_product_lane(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.fixture["_initialize"](root)
            configured = self.fixture["PRODUCT"].configure(
                (root / "provider/provider.toml").read_bytes()
            )
            expected_implementation_refs = tuple(
                implementation.identity.implementation_ref
                for implementation in self.fixture["PRODUCT"].implementations
            )

            self.assertEqual(
                tuple(
                    lane.implementation.identity.implementation_ref
                    for lane in configured.lanes
                ),
                expected_implementation_refs,
            )
            for implementation_ref in expected_implementation_refs:
                with self.subTest(implementation_ref=implementation_ref):
                    self.assertTrue(
                        (
                            root
                            / "provider/implementations"
                            / f"{implementation_ref}.toml"
                        ).is_file()
                    )

    def test_each_non_scenario_lane_receives_a_valid_empty_feed(self) -> None:
        scenario_analysis_kind_ref = self.fixture["E01_ANALYSIS_KIND_REF"]
        non_scenario_analysis_kind_refs = tuple(
            implementation.identity.analysis_kind_ref
            for implementation in self.fixture["PRODUCT"].implementations
            if implementation.identity.analysis_kind_ref
            != scenario_analysis_kind_ref
        )
        for analysis_kind_ref in non_scenario_analysis_kind_refs:
            with self.subTest(analysis_kind_ref=analysis_kind_ref):
                query = render_job_feed_query(
                    analysis_kind_ref=analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    limit=10,
                ).decode("ascii")
                response = self.fixture["_ServerAHandler"]._feed(
                    SimpleNamespace(),
                    query,
                )

                self.assertEqual(
                    parse_job_feed_page(
                        canonical_json_bytes(response),
                        analysis_kind_ref=analysis_kind_ref,
                        has_provider_execution_attempt=False,
                        limit=10,
                    ),
                    JobFeedPage(
                        has_provider_execution_attempt=False,
                        jobs=(),
                        next_cursor=None,
                    ),
                )

    def test_attempt_reconciliation_receives_a_valid_empty_inventory(
        self,
    ) -> None:
        query = render_execution_attempt_inventory_query(
            limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
        ).decode("ascii")
        response = self.fixture["_ServerAHandler"]._attempt_inventory(
            SimpleNamespace(),
            query,
        )

        self.assertEqual(
            parse_execution_attempt_inventory_page(
                canonical_json_bytes(response),
                limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
            ),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        )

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
