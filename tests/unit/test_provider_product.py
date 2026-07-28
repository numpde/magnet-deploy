from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_implementation_definition import (
    AnalysisImplementationDefinition,
)
from magnet_provider.capability_lane import (
    CapabilityLaneSpec,
    ProductAnalysisImplementation,
)
from magnet_provider.provider_policy import CapabilityLanePolicy, ProviderSharedPolicy
from magnet_provider.provider_product import (
    ProviderExecutionPlan,
    ProviderProduct,
    provider_contract_inventory,
    require_product_execution_plan,
)


_DECODER = Mock()


def _definition(
    *,
    implementation_ref: str = "fixture",
    analysis_kind_ref: str = "fixture_analysis",
) -> AnalysisImplementationDefinition:
    identity = AnalysisImplementationIdentity(
        implementation_ref,
        analysis_kind_ref,
        f"{implementation_ref}_runner",
        f"{implementation_ref}.runner.v1",
    )
    return AnalysisImplementationDefinition(
        identity=identity,
        result_schema_id=f"{implementation_ref}.result.v1",
        maximum_result_bytes=1,
        failure_policy_path=Path(f"/{implementation_ref}.policy.toml"),
        parse_failure_policy=Mock(),
        terminal_state_slot=f"terminal-intent.{implementation_ref}.v1.json",
    )


def _implementation(
    definition: AnalysisImplementationDefinition,
) -> ProductAnalysisImplementation:
    return ProductAnalysisImplementation(definition, Mock())


def _lane(implementation: ProductAnalysisImplementation) -> CapabilityLaneSpec:
    policy = CapabilityLanePolicy(
        generation_id="fixture-generation",
        not_before=datetime(2026, 7, 17, tzinfo=UTC),
        not_after=None,
        feed_page_size=1,
        feed_maximum_pages=1,
        operational_poll_interval_seconds=1,
        maximum_cancellation_observation_gap_seconds=1,
        analysis_unavailable_initial_retry_interval_seconds=1,
        analysis_unavailable_maximum_retry_interval_seconds=1,
    )
    return CapabilityLaneSpec(implementation, policy)


def _shared_policy() -> ProviderSharedPolicy:
    return ProviderSharedPolicy(
        server_a_origin="https://api.example.test",
        server_a_http_io_timeout_seconds=1,
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=1,
    )


def _two_implementation_plan() -> tuple[ProviderProduct, ProviderExecutionPlan]:
    first = _definition()
    second = _definition(
        implementation_ref="other",
        analysis_kind_ref="other_analysis",
    )
    implementations = (_implementation(first), _implementation(second))
    product = ProviderProduct(
        product_id="fixture",
        implementations=implementations,
        decode_document=_DECODER,
    )
    plan = ProviderExecutionPlan(
        product_id="fixture",
        config_schema_id="fixture.config.v1",
        shared=_shared_policy(),
        lanes=tuple(_lane(item) for item in implementations),
    )
    return product, plan


class ProviderProductTests(unittest.TestCase):
    def test_contract_inventory_preserves_product_order(self) -> None:
        product, _plan = _two_implementation_plan()

        self.assertEqual(
            provider_contract_inventory(product),
            b'{"capabilities":[{"capability_key":"fixture",'
            b'"runner_contract_id":"fixture.runner.v1",'
            b'"runner_ref":"fixture_runner"},{"capability_key":"other",'
            b'"runner_contract_id":"other.runner.v1",'
            b'"runner_ref":"other_runner"}],"product_id":"fixture"}',
        )

    def test_decode_supplies_exact_product_composition(self) -> None:
        implementations = (_implementation(_definition()),)
        decoder = Mock(return_value=Mock())
        product = ProviderProduct("fixture", implementations, decoder)

        product.decode_config(b"policy")

        decoder.assert_called_once_with(
            b"policy",
            product_id="fixture",
            implementations=implementations,
        )

    def test_rejects_duplicate_implementation_refs_and_analysis_kinds(self) -> None:
        first = _definition()
        for second, reason in (
            (_definition(analysis_kind_ref="other_analysis"), "implementation refs"),
            (_definition(implementation_ref="other"), "analysis kinds"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                ProviderProduct(
                    product_id="fixture",
                    implementations=(
                        _implementation(first),
                        _implementation(second),
                    ),
                    decode_document=_DECODER,
                )

    def test_rejects_duplicate_terminal_state_slots(self) -> None:
        first = _definition()
        second = replace(
            _definition(
                implementation_ref="other",
                analysis_kind_ref="other_analysis",
            ),
            terminal_state_slot=first.terminal_state_slot,
        )

        with self.assertRaisesRegex(ValueError, "terminal state slots"):
            ProviderProduct(
                product_id="fixture",
                implementations=(
                    _implementation(first),
                    _implementation(second),
                ),
                decode_document=_DECODER,
            )

    def test_product_plan_accepts_exact_implementation_order(self) -> None:
        product, plan = _two_implementation_plan()

        self.assertIs(require_product_execution_plan(product, plan), plan)

    def test_product_identity_distinguishes_equal_implementation_sets(self) -> None:
        first_product, plan = _two_implementation_plan()
        second_product = replace(first_product, product_id="other")

        self.assertIs(require_product_execution_plan(first_product, plan), plan)
        with self.assertRaisesRegex(ValueError, "product identity"):
            require_product_execution_plan(second_product, plan)

    def test_product_plan_rejects_implementation_drift(self) -> None:
        product, matching = _two_implementation_plan()
        first, _second = product.implementations
        third = _definition(
            implementation_ref="third",
            analysis_kind_ref="third_analysis",
        )
        copied = replace(first)
        replacement_preparer = ProductAnalysisImplementation(
            first.definition,
            Mock(),
        )
        for lanes in (
            (matching.lanes[1], matching.lanes[0]),
            (_lane(first),),
            (*matching.lanes, _lane(_implementation(third))),
            (_lane(copied), matching.lanes[1]),
            (_lane(replacement_preparer), matching.lanes[1]),
        ):
            with self.assertRaisesRegex(ValueError, "product order"):
                require_product_execution_plan(
                    product,
                    ProviderExecutionPlan(
                        "fixture", "fixture.config.v1", _shared_policy(), lanes
                    ),
                )

if __name__ == "__main__":
    unittest.main()
