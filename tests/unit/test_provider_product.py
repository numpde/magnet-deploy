from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    RunnerContractRequirement,
)
from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy
from magnet_provider.provider_product import (
    DecodedProviderPolicy,
    ProviderPolicyDecoder,
    ProviderProduct,
    provider_contract_inventory,
)
from magnet_provider.run_generation import CreatedAtWindow


_DECODER = Mock()


def _implementation(
    *,
    implementation_ref: str = "fixture",
    analysis_kind_ref: str = "fixture_analysis",
    runner_backed: bool = True,
) -> AnalysisImplementation:
    identity = AnalysisImplementationIdentity(
        implementation_ref,
        analysis_kind_ref,
    )
    return AnalysisImplementation(
        identity=identity,
        runner_requirement=(
            RunnerContractRequirement(
                f"{implementation_ref}_runner",
                f"{implementation_ref}.runner.v1",
            )
            if runner_backed
            else None
        ),
        result_schema_id=f"{implementation_ref}.result.v1",
        maximum_result_bytes=1,
        failure_policy_path=Path(f"/{implementation_ref}.policy.toml"),
        parse_failure_policy=Mock(),
        terminal_state_slot=f"terminal-intent.{implementation_ref}.v1.json",
        hello_description_path=Path(f"/{implementation_ref}.hello.md"),
        prepare=Mock(),
    )


def _policy(generation_id: str) -> AnalysisLanePolicy:
    return AnalysisLanePolicy(
        generation_id=generation_id,
        generation_scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
        feed_page_size=1,
        feed_maximum_pages=1,
        operational_poll_interval_seconds=1,
        maximum_cancellation_observation_gap_seconds=1,
        analysis_unavailable_initial_retry_interval_seconds=1,
        analysis_unavailable_maximum_retry_interval_seconds=1,
    )


def _shared_policy() -> ProviderSharedPolicy:
    return ProviderSharedPolicy(
        server_a_origin="https://api.example.test",
        server_a_http_io_timeout_seconds=1,
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=1,
        hello_display_name="Fixture provider",
        hello_description="Fixture service",
        hello_publication_interval_seconds=60,
    )


def _two_implementation_product(
    *, decode_policy: ProviderPolicyDecoder = _DECODER
) -> ProviderProduct:
    return ProviderProduct(
        product_id="fixture",
        implementations=(
            _implementation(),
            _implementation(
                implementation_ref="other",
                analysis_kind_ref="other_analysis",
            ),
        ),
        decode_policy=decode_policy,
    )


class ProviderProductTests(unittest.TestCase):
    def test_contract_inventory_preserves_product_order(self) -> None:
        product = _two_implementation_product()

        self.assertEqual(
            provider_contract_inventory(product),
            b'{"implementations":[{"implementation_ref":"fixture",'
            b'"runner_contract_id":"fixture.runner.v1",'
            b'"runner_ref":"fixture_runner"},{"implementation_ref":"other",'
            b'"runner_contract_id":"other.runner.v1",'
            b'"runner_ref":"other_runner"}],"product_id":"fixture"}',
        )

    def test_contract_inventory_omits_runner_facts_for_runnerless_implementation(
        self,
    ) -> None:
        product = ProviderProduct(
            product_id="fixture",
            implementations=(
                _implementation(),
                _implementation(
                    implementation_ref="spool",
                    analysis_kind_ref="spool_analysis",
                    runner_backed=False,
                ),
            ),
            decode_policy=_DECODER,
        )

        self.assertEqual(
            provider_contract_inventory(product),
            b'{"implementations":[{"implementation_ref":"fixture",'
            b'"runner_contract_id":"fixture.runner.v1",'
            b'"runner_ref":"fixture_runner"},'
            b'{"implementation_ref":"spool"}],"product_id":"fixture"}',
        )

    def test_configure_joins_reversed_policy_to_product_implementations(self) -> None:
        first_policy = _policy("first-generation")
        second_policy = _policy("second-generation")
        decoder = Mock(
            return_value=DecodedProviderPolicy(
                config_schema_id="fixture.config.v1",
                shared=_shared_policy(),
                implementation_policies=(
                    ("other", second_policy),
                    ("fixture", first_policy),
                ),
            )
        )
        product = _two_implementation_product(decode_policy=decoder)

        configured = product.configure(b"policy")

        decoder.assert_called_once_with(
            b"policy",
            expected_product_id="fixture",
            expected_implementation_refs=("fixture", "other"),
        )
        self.assertEqual(configured.config_schema_id, "fixture.config.v1")
        self.assertIs(configured.lanes[0].implementation, product.implementations[0])
        self.assertIs(configured.lanes[1].implementation, product.implementations[1])
        self.assertIs(configured.lanes[0].policy, first_policy)
        self.assertIs(configured.lanes[1].policy, second_policy)

    def test_decoder_cannot_substitute_implementation_objects(self) -> None:
        product_implementation = _implementation()
        copied = replace(product_implementation, prepare=Mock())
        foreign = _implementation(
            implementation_ref="foreign",
            analysis_kind_ref="foreign_analysis",
        )

        def policy_from(candidate: AnalysisImplementation) -> DecodedProviderPolicy:
            return DecodedProviderPolicy(
                "fixture.config.v1",
                _shared_policy(),
                (
                    (
                        candidate.identity.implementation_ref,
                        _policy("fixture-generation"),
                    ),
                ),
            )

        product = ProviderProduct(
            product_id="fixture",
            implementations=(product_implementation,),
            decode_policy=Mock(return_value=policy_from(copied)),
        )

        configured = product.configure(b"policy")

        self.assertIs(configured.lanes[0].implementation, product_implementation)
        with self.assertRaisesRegex(ValueError, "do not match product"):
            replace(
                product,
                decode_policy=Mock(return_value=policy_from(foreign)),
            ).configure(b"policy")

    def test_configure_rejects_policy_ref_drift(self) -> None:
        product = _two_implementation_product()
        cases = (
            (("fixture",), "do not match"),
            (("fixture", "other", "foreign"), "do not match"),
            (("fixture", "fixture"), "must be unique"),
        )
        for refs, reason in cases:
            with self.subTest(refs=refs), self.assertRaisesRegex(ValueError, reason):
                decoded = DecodedProviderPolicy(
                    "fixture.config.v1",
                    _shared_policy(),
                    tuple((ref, _policy(ref)) for ref in refs),
                )
                replace(product, decode_policy=Mock(return_value=decoded)).configure(
                    b"policy"
                )

    def test_rejects_duplicate_implementation_refs_and_analysis_kinds(self) -> None:
        first = _implementation()
        for second, reason in (
            (_implementation(analysis_kind_ref="other_analysis"), "implementation refs"),
            (_implementation(implementation_ref="other"), "analysis kinds"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                ProviderProduct(
                    product_id="fixture",
                    implementations=(first, second),
                    decode_policy=_DECODER,
                )

    def test_rejects_duplicate_terminal_state_slots(self) -> None:
        first = _implementation()
        second = replace(
            _implementation(
                implementation_ref="other",
                analysis_kind_ref="other_analysis",
            ),
            terminal_state_slot=first.terminal_state_slot,
        )

        with self.assertRaisesRegex(ValueError, "terminal state slots"):
            ProviderProduct(
                product_id="fixture",
                implementations=(first, second),
                decode_policy=_DECODER,
            )


if __name__ == "__main__":
    unittest.main()
