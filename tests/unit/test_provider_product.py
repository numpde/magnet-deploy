from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.provider_product import ProviderProduct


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
        prepare_binding=Mock(),
        terminal_state_slot=f"terminal-intent.{key}.v1.json",
    )


class ProviderProductTests(unittest.TestCase):
    def test_retains_one_closed_capability_tuple(self) -> None:
        capabilities = (_capability(),)
        product = ProviderProduct(capabilities=capabilities, decode_config=_DECODER)

        self.assertIs(product.capabilities, capabilities)
        self.assertIs(product.decode_config, _DECODER)

    def test_rejects_empty_or_non_tuple_capabilities(self) -> None:
        for capabilities in ((), [_capability()]):
            with self.subTest(capabilities=capabilities), self.assertRaises(TypeError):
                ProviderProduct(  # type: ignore[arg-type]
                    capabilities=capabilities,
                    decode_config=_DECODER,
                )

    def test_rejects_non_definition_members(self) -> None:
        with self.assertRaisesRegex(TypeError, "CapabilityDefinition"):
            ProviderProduct(  # type: ignore[arg-type]
                capabilities=(object(),),
                decode_config=_DECODER,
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
                    capabilities=(first, second), decode_config=_DECODER
                )

    def test_rejects_duplicate_terminal_state_slots(self) -> None:
        first = _capability()
        second = replace(
            _capability(key="other", analysis_kind_ref="other_analysis"),
            terminal_state_slot=first.terminal_state_slot,
        )

        with self.assertRaisesRegex(ValueError, "terminal state slots"):
            ProviderProduct(capabilities=(first, second), decode_config=_DECODER)

    def test_rejects_non_callable_decoder(self) -> None:
        with self.assertRaisesRegex(TypeError, "decode_config"):
            ProviderProduct(
                capabilities=(_capability(),),
                decode_config=object(),  # type: ignore[arg-type]
            )

    def test_rejects_product_subclass(self) -> None:
        class ProductSubclass(ProviderProduct):
            pass

        with self.assertRaisesRegex(TypeError, "exact ProviderProduct"):
            ProductSubclass(capabilities=(_capability(),), decode_config=_DECODER)


if __name__ == "__main__":
    unittest.main()
