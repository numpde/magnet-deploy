"""Keep the production-image provider proof on the current lifecycle contract."""

from __future__ import annotations

from pathlib import Path
import runpy
import tempfile
import threading
from types import SimpleNamespace
import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from provider_core.validation.upstream.nmr.v1.job_feed import JobPage, read_jobs_page
from provider_core.adapters.nmr.v1.discovery import jobs_query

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
            prepare_route = runpy.run_path(
                "/test-suites/integration/provider_route_fixture.py"
            )["prepare_route"]
            frozen_policy = root / "provider/process-v1-7.toml"
            prepare_route(
                root / "provider/provider.toml", frozen_policy,
                root / "provider/route.compose.json",
                network_id="a" * 64, fixture_ip="192.0.2.7",
                image="sha256:" + "b" * 64, project="magnet-proof-default-contract",
            )
            configured = self.fixture["PRODUCT"].configure(
                frozen_policy.read_bytes()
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
                query = jobs_query(
                    analysis_kind_ref=analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    limit=10, cursor=None,
                ).decode("ascii")
                response = self.fixture["_ServerAHandler"]._feed(
                    SimpleNamespace(),
                    query,
                )

                self.assertEqual(
                    read_jobs_page(
                        canonical_json_bytes(response),
                        analysis_kind_ref=analysis_kind_ref,
                        has_provider_execution_attempt=False,
                        limit=10,
                    ),
                    JobPage(
                        analysis_kind_ref=analysis_kind_ref,
                        has_provider_execution_attempt=False,
                        jobs=(),
                        next_cursor=None,
                    ),
                )

    def test_scenario_lane_accepts_fresh_only_first_feed(self) -> None:
        state = self.fixture["_State"](unavailability_expected=False)
        handler = SimpleNamespace(server=SimpleNamespace(state=state))
        query = jobs_query(
            analysis_kind_ref=self.fixture["E01_ANALYSIS_KIND_REF"],
            has_provider_execution_attempt=False, limit=10, cursor=None,
        ).decode("ascii")
        page = self.fixture["_ServerAHandler"]._feed(handler, query)
        self.assertFalse(page["has_provider_execution_attempt"])
        self.assertEqual(len(page["jobs"]), 1)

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
