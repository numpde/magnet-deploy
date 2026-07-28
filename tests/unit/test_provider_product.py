from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.capability_lane import (
    CapabilityLaneSpec,
    CapabilityRegistration,
)
from magnet_provider.provider_policy import CapabilityLanePolicy, ProviderSharedPolicy
from magnet_provider.provider_product import (
    ProviderExecutionPlan,
    ProviderProduct,
    provider_contract_inventory,
    require_product_execution_plan,
)


_DECODER = Mock()


def _capability(
    *,
    key: str = "fixture",
    analysis_kind_ref: str = "fixture_analysis",
) -> CapabilityDefinition:
    identity = CapabilityIdentity(
        key,
        analysis_kind_ref,
        f"{key}_runner",
        f"{key}.runner.v1",
    )
    return CapabilityDefinition(
        identity=identity,
        result_schema_id=f"{key}.result.v1",
        maximum_result_bytes=1,
        failure_policy_path=Path(f"/{key}.policy.toml"),
        parse_failure_policy=Mock(),
        terminal_state_slot=f"terminal-intent.{key}.v1.json",
    )


def _registration(definition: CapabilityDefinition) -> CapabilityRegistration:
    return CapabilityRegistration(definition, Mock())


def _lane(registration: CapabilityRegistration) -> CapabilityLaneSpec:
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
    return CapabilityLaneSpec(registration, policy)


def _shared_policy() -> ProviderSharedPolicy:
    return ProviderSharedPolicy(
        server_a_origin="https://api.example.test",
        server_a_http_io_timeout_seconds=1,
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=1,
    )


def _two_capability_plan() -> tuple[ProviderProduct, ProviderExecutionPlan]:
    first = _capability()
    second = _capability(key="other", analysis_kind_ref="other_analysis")
    registrations = (_registration(first), _registration(second))
    product = ProviderProduct(
        product_id="fixture",
        registrations=registrations,
        decode_document=_DECODER,
    )
    plan = ProviderExecutionPlan(
        product_id="fixture",
        config_schema_id="fixture.config.v1",
        shared=_shared_policy(),
        lanes=tuple(_lane(item) for item in registrations),
    )
    return product, plan


class ProviderProductTests(unittest.TestCase):
    def test_contract_inventory_preserves_product_order(self) -> None:
        product, _plan = _two_capability_plan()

        self.assertEqual(
            provider_contract_inventory(product),
            b'{"capabilities":[{"capability_key":"fixture",'
            b'"runner_contract_id":"fixture.runner.v1",'
            b'"runner_ref":"fixture_runner"},{"capability_key":"other",'
            b'"runner_contract_id":"other.runner.v1",'
            b'"runner_ref":"other_runner"}],"product_id":"fixture"}',
        )

    def test_retains_one_closed_registration_tuple(self) -> None:
        registrations = (_registration(_capability()),)
        product = ProviderProduct(
            product_id="fixture",
            registrations=registrations,
            decode_document=_DECODER,
        )

        self.assertEqual(product.product_id, "fixture")
        self.assertIs(product.registrations, registrations)
        self.assertIs(product.decode_document, _DECODER)

    def test_decode_supplies_exact_product_composition(self) -> None:
        registrations = (_registration(_capability()),)
        decoder = Mock(return_value=Mock())
        product = ProviderProduct("fixture", registrations, decoder)

        product.decode_config(b"policy")

        decoder.assert_called_once_with(
            b"policy",
            product_id="fixture",
            registrations=registrations,
        )

    def test_rejects_invalid_product_ids(self) -> None:
        invalid = (object(), "", "Upper", "two__parts", "trailing_", "a" * 129)
        for product_id in invalid:
            with self.subTest(product_id=product_id), self.assertRaises(ValueError):
                ProviderProduct(  # type: ignore[arg-type]
                    product_id=product_id,
                    registrations=(_registration(_capability()),),
                    decode_document=_DECODER,
                )

    def test_rejects_empty_or_non_tuple_registrations(self) -> None:
        for registrations in ((), [_registration(_capability())]):
            with self.subTest(registrations=registrations), self.assertRaises(TypeError):
                ProviderProduct(  # type: ignore[arg-type]
                    product_id="fixture",
                    registrations=registrations,
                    decode_document=_DECODER,
                )

    def test_rejects_non_registration_members(self) -> None:
        with self.assertRaisesRegex(TypeError, "CapabilityRegistration"):
            ProviderProduct(  # type: ignore[arg-type]
                product_id="fixture",
                registrations=(object(),),
                decode_document=_DECODER,
            )

    def test_rejects_duplicate_capability_keys_and_analysis_kinds(self) -> None:
        first = _capability()
        for second, reason in (
            (_capability(analysis_kind_ref="other_analysis"), "keys"),
            (_capability(key="other"), "analysis kinds"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ValueError, reason
            ):
                ProviderProduct(
                    product_id="fixture",
                    registrations=(_registration(first), _registration(second)),
                    decode_document=_DECODER,
                )

    def test_rejects_duplicate_terminal_state_slots(self) -> None:
        first = _capability()
        second = replace(
            _capability(key="other", analysis_kind_ref="other_analysis"),
            terminal_state_slot=first.terminal_state_slot,
        )

        with self.assertRaisesRegex(ValueError, "terminal state slots"):
            ProviderProduct(
                product_id="fixture",
                registrations=(_registration(first), _registration(second)),
                decode_document=_DECODER,
            )

    def test_rejects_non_callable_decoder(self) -> None:
        with self.assertRaisesRegex(TypeError, "decode_document"):
            ProviderProduct(
                product_id="fixture",
                registrations=(_registration(_capability()),),
                decode_document=object(),  # type: ignore[arg-type]
            )

    def test_rejects_product_subclass(self) -> None:
        class ProductSubclass(ProviderProduct):
            pass

        with self.assertRaisesRegex(TypeError, "exact ProviderProduct"):
            ProductSubclass(
                product_id="fixture",
                registrations=(_registration(_capability()),),
                decode_document=_DECODER,
            )

    def test_execution_plan_retains_exact_configured_lanes(self) -> None:
        shared = _shared_policy()
        lanes = (_lane(_registration(_capability())),)

        plan = ProviderExecutionPlan(
            product_id="fixture",
            config_schema_id="fixture.config.v1",
            shared=shared,
            lanes=lanes,
        )

        self.assertEqual(plan.product_id, "fixture")
        self.assertEqual(plan.config_schema_id, "fixture.config.v1")
        self.assertIs(plan.shared, shared)
        self.assertIs(plan.lanes, lanes)

    def test_execution_plan_rejects_unowned_shapes(self) -> None:
        for schema_id in ("unsafe schema", "unsafe\nschema", "a" * 129):
            with self.subTest(schema_id=schema_id), self.assertRaises(ValueError):
                ProviderExecutionPlan(
                    "fixture",
                    schema_id,
                    _shared_policy(),
                    (_lane(_registration(_capability())),),
                )
        with self.assertRaises(ValueError):
            ProviderExecutionPlan(
                "Upper",
                "fixture.config.v1",
                _shared_policy(),
                (_lane(_registration(_capability())),),
            )
        with self.assertRaises(TypeError):
            ProviderExecutionPlan(  # type: ignore[arg-type]
                "fixture",
                "fixture.config.v1",
                object(),
                (_lane(_registration(_capability())),),
            )
        with self.assertRaises(TypeError):
            ProviderExecutionPlan("fixture", "fixture.config.v1", _shared_policy(), ())
        with self.assertRaises(TypeError):
            ProviderExecutionPlan(  # type: ignore[arg-type]
                "fixture", "fixture.config.v1", _shared_policy(), (object(),)
            )

    def test_product_plan_accepts_exact_registration_order(self) -> None:
        product, plan = _two_capability_plan()

        self.assertIs(require_product_execution_plan(product, plan), plan)

    def test_product_identity_distinguishes_equal_capability_sets(self) -> None:
        first_product, plan = _two_capability_plan()
        second_product = replace(first_product, product_id="other")

        self.assertIs(require_product_execution_plan(first_product, plan), plan)
        with self.assertRaisesRegex(ValueError, "product identity"):
            require_product_execution_plan(second_product, plan)

    def test_product_plan_rejects_registration_drift(self) -> None:
        product, matching = _two_capability_plan()
        first, _second = product.registrations
        third = _capability(key="third", analysis_kind_ref="third_analysis")
        copied = replace(first)
        replacement_preparer = CapabilityRegistration(first.definition, Mock())
        for lanes in (
            (matching.lanes[1], matching.lanes[0]),
            (_lane(first),),
            (*matching.lanes, _lane(_registration(third))),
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

    def test_product_plan_rejects_wrong_carrier(self) -> None:
        product = ProviderProduct(
            product_id="fixture",
            registrations=(_registration(_capability()),),
            decode_document=_DECODER,
        )

        with self.assertRaisesRegex(TypeError, "exact ProviderExecutionPlan"):
            require_product_execution_plan(product, object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
