from __future__ import annotations

from provider_core.delivery_client import DeliveryEndpoint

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
from magnet_provider.analysis_lane import ConfiguredAnalysisLane
from magnet_provider.provider_policy import (
    AnalysisLanePolicy,
    ProviderSharedPolicy,
    ProviderDeliveryPolicy,
)
from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderPolicyDecoder,
    ProviderProduct,
    provider_contract_inventory,
)
from magnet_provider.run_generation import CreatedAtWindow
from magnet_provider.signing_identity import ProviderSigningIdentity


_DECODER = Mock()
_SIGNING_IDENTITY = ProviderSigningIdentity(
    "run",
    "provider:fixture",
    "credential:run-fixture-ed25519",
)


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
        server_a_proxy_socket="/run/provider-api/proxy.sock",
        server_a_http_io_timeout_seconds=1,
        server_a_retirement_seconds=3,
        server_a_topology="dev-local",
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=1,
        hello_display_name="Fixture provider",
        hello_description="Fixture service",
        hello_publication_interval_seconds=60,
        delivery=ProviderDeliveryPolicy(DeliveryEndpoint("https://api.example.test", "provider:fixture", Path("/run/provider-delivery/api.sock"), 65531), 30, 5),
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


def _configured_lane(
    implementation: AnalysisImplementation | None = None,
) -> ConfiguredAnalysisLane:
    return ConfiguredAnalysisLane(
        implementation or _implementation(),
        _policy("fixture-generation"),
    )


def _duplicate_implementation_cases(
) -> tuple[tuple[tuple[AnalysisImplementation, AnalysisImplementation], str], ...]:
    first = _implementation()
    return (
        (
            (first, _implementation(analysis_kind_ref="other_analysis")),
            "implementation refs",
        ),
        (
            (first, _implementation(implementation_ref="other")),
            "analysis kinds",
        ),
    )


class DecodedProviderPolicyTests(unittest.TestCase):
    def test_retains_one_exact_valid_policy_inventory(self) -> None:
        shared = _shared_policy()
        policy = _policy("fixture-generation")
        decoded = DecodedProviderPolicy(
            "fixture.config.v1", _SIGNING_IDENTITY, shared, (("fixture", policy),)
        )

        self.assertIs(decoded.shared, shared)
        self.assertIs(decoded.implementation_policies[0][1], policy)

    def test_rejects_invalid_carrier_fields_and_duplicate_refs(self) -> None:
        valid = {
            "config_schema_id": "fixture.config.v1",
            "signing_identity": _SIGNING_IDENTITY,
            "shared": _shared_policy(),
            "implementation_policies": (("fixture", _policy("fixture")),),
        }
        cases = (
            ("config_schema_id", "", ValueError),
            ("config_schema_id", "bad\0schema", ValueError),
            ("config_schema_id", "\ud800", ValueError),
            ("signing_identity", object(), TypeError),
            ("shared", object(), TypeError),
            ("implementation_policies", [], TypeError),
            ("implementation_policies", (), TypeError),
            (
                "implementation_policies",
                (["fixture", _policy("fixture")],),
                TypeError,
            ),
            ("implementation_policies", (("fixture",),), TypeError),
            (
                "implementation_policies",
                (("Upper", _policy("fixture")),),
                ValueError,
            ),
            ("implementation_policies", (("fixture", object()),), TypeError),
            (
                "implementation_policies",
                (
                    ("fixture", _policy("first")),
                    ("fixture", _policy("second")),
                ),
                ValueError,
            ),
        )
        for field, value, error_type in cases:
            with self.subTest(field=field, value=value), self.assertRaises(error_type):
                DecodedProviderPolicy(**{**valid, field: value})


class ConfiguredProviderTests(unittest.TestCase):
    def test_retains_exact_valid_configured_inventory(self) -> None:
        shared = _shared_policy()
        lane = _configured_lane()
        configured = ConfiguredProvider(
            "fixture", "fixture.config.v1", _SIGNING_IDENTITY, shared, (lane,)
        )

        self.assertEqual(configured.product_id, "fixture")
        self.assertIs(configured.shared, shared)
        self.assertIs(configured.lanes[0], lane)

    def test_rejects_invalid_fields(self) -> None:
        lane = _configured_lane()
        valid = {
            "product_id": "fixture",
            "config_schema_id": "fixture.config.v1",
            "signing_identity": _SIGNING_IDENTITY,
            "shared": _shared_policy(),
            "lanes": (lane,),
        }
        cases = (
            ("product_id", "", ValueError),
            ("product_id", "Upper", ValueError),
            ("config_schema_id", "", ValueError),
            ("signing_identity", object(), TypeError),
            ("shared", object(), TypeError),
            ("lanes", [], TypeError),
            ("lanes", (), TypeError),
            ("lanes", (object(),), TypeError),
        )
        for field, value, error_type in cases:
            with self.subTest(field=field, value=value), self.assertRaises(error_type):
                ConfiguredProvider(**{**valid, field: value})

    def test_rejects_every_duplicate_static_implementation_fact(self) -> None:
        for implementations, reason in _duplicate_implementation_cases():
            lanes = tuple(_configured_lane(item) for item in implementations)
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                ConfiguredProvider(
                    "fixture",
                    "fixture.config.v1",
                    _SIGNING_IDENTITY,
                    _shared_policy(),
                    lanes,
                )


class ProviderProductTests(unittest.TestCase):
    def test_rejects_invalid_product_shape_before_inventory_use(self) -> None:
        valid = {
            "product_id": "fixture",
            "implementations": (_implementation(),),
            "decode_policy": _DECODER,
        }
        cases = (
            ("product_id", "", ValueError),
            ("product_id", "Upper", ValueError),
            ("product_id", "two__parts", ValueError),
            ("product_id", "a" * 129, ValueError),
            ("implementations", [], TypeError),
            ("implementations", (), TypeError),
            ("implementations", (object(),), TypeError),
            ("decode_policy", None, TypeError),
        )
        for field, value, error_type in cases:
            with self.subTest(field=field, value=value), self.assertRaises(error_type):
                ProviderProduct(**{**valid, field: value})

    def test_inventory_requires_exact_product(self) -> None:
        class ProductLookalike:
            implementations = (_implementation(),)
            product_id = "fixture"

        with self.assertRaisesRegex(TypeError, "ProviderProduct"):
            provider_contract_inventory(ProductLookalike())  # type: ignore[arg-type]

    def test_configure_rejects_decoder_lookalikes_and_subclasses(self) -> None:
        product = ProviderProduct(
            product_id="fixture",
            implementations=(_implementation(),),
            decode_policy=_DECODER,
        )
        valid = DecodedProviderPolicy(
            "fixture.config.v1",
            _SIGNING_IDENTITY,
            _shared_policy(),
            (("fixture", _policy("fixture")),),
        )

        class DecodedLookalike:
            config_schema_id = valid.config_schema_id
            signing_identity = valid.signing_identity
            shared = valid.shared
            implementation_policies = valid.implementation_policies

        class DecodedSubclass(DecodedProviderPolicy):
            pass

        for decoded in (
            DecodedLookalike(),
            DecodedSubclass(
                valid.config_schema_id,
                valid.signing_identity,
                valid.shared,
                valid.implementation_policies,
            ),
        ):
            with self.subTest(decoded=decoded), self.assertRaisesRegex(
                TypeError, "DecodedProviderPolicy"
            ):
                replace(
                    product, decode_policy=Mock(return_value=decoded)
                ).configure(b"policy")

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
                signing_identity=_SIGNING_IDENTITY,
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
        self.assertEqual(configured.product_id, product.product_id)
        self.assertIs(configured.shared, decoder.return_value.shared)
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
                _SIGNING_IDENTITY,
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
                    _SIGNING_IDENTITY,
                    _shared_policy(),
                    tuple((ref, _policy(ref)) for ref in refs),
                )
                replace(product, decode_policy=Mock(return_value=decoded)).configure(
                    b"policy"
                )

    def test_rejects_every_duplicate_static_implementation_fact(self) -> None:
        for implementations, reason in _duplicate_implementation_cases():
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                ProviderProduct(
                    product_id="fixture",
                    implementations=implementations,
                    decode_policy=_DECODER,
                )


if __name__ == "__main__":
    unittest.main()
