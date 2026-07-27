"""Pin the default product's deployed v1 configuration contract."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import unittest
from unittest.mock import patch, sentinel

from magnet_provider.provider_product import ProviderExecutionPlan
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_CAPABILITY,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import E01BindingConfig
from magnet_provider_products.default import PRODUCT
from magnet_provider_products.default import config_v1


_EXAMPLE = Path("/reviewed-root/config/provider.toml.example").read_text(
    encoding="utf-8"
)


def _changed(old: str, new: str) -> bytes:
    if old not in _EXAMPLE:
        raise AssertionError("config example no longer contains test authority")
    return _EXAMPLE.replace(old, new).encode("utf-8")


def _changed_many(*changes: tuple[str, str]) -> bytes:
    text = _EXAMPLE
    for old, new in changes:
        if old not in text:
            raise AssertionError("config example no longer contains test authority")
        text = text.replace(old, new)
    return text.encode("utf-8")


def _non_table_runner() -> bytes:
    text = _EXAMPLE.replace(
        'schema_id = "magnet.provider.process.config.v1"',
        'schema_id = "magnet.provider.process.config.v1"\nrunner = true',
    )
    return text.replace(
        "[runner]\nstartup_timeout_seconds = 45\nrequest_timeout_seconds = 300\n",
        "",
    ).encode("utf-8")


def _decode(raw: bytes, *, maximum_drain: float = 330) -> ProviderExecutionPlan:
    return config_v1.decode_config_v1(
        raw,
        product_id="default",
        maximum_shutdown_drain_seconds=maximum_drain,
    )


def _decode_product(
    raw: bytes,
    *,
    maximum_drain: float = 330,
) -> ProviderExecutionPlan:
    return PRODUCT.decode_config(
        raw,
        maximum_shutdown_drain_seconds=maximum_drain,
    )


_DOCUMENT_ERRORS = (
    (b"\xff", "provider configuration is not valid TOML"),
    (
        _changed("config.v1", "config.unknown"),
        "provider configuration schema_id is not supported",
    ),
    (
        _changed("[attempt_observation]", "[unknown_observation]"),
        "provider configuration is missing required top-level entry: "
        "[attempt_observation]",
    ),
    (
        _changed(
            'schema_id = "magnet.provider.process.config.v1"',
            'schema_id = "magnet.provider.process.config.v1"\nunknown = true',
        ),
        "provider configuration contains 1 unexpected top-level entry",
    ),
)
_TABLE_ERRORS = (
    (
        _non_table_runner(),
        "provider configuration [runner] must be a table",
    ),
    (
        _changed("request_timeout_seconds = 300\n", ""),
        "provider configuration [runner] is missing required field: "
        "request_timeout_seconds",
    ),
    (
        _changed("request_timeout_seconds = 300", "request_timeout_seconds = 300\nextra = 1"),
        "provider configuration [runner] contains 1 unexpected field",
    ),
)
_POLICY_ERRORS = (
    (
        _changed("request_timeout_seconds = 300", "request_timeout_seconds = true"),
        "provider configuration runner request timeout is invalid",
    ),
    (
        _changed("startup_timeout_seconds = 45", "startup_timeout_seconds = 46"),
        "provider configuration runner startup timeout exceeds its provider maximum",
    ),
    (
        _changed("turn_timeout_seconds = 60", "turn_timeout_seconds = 25"),
        "provider configuration E01 policy is invalid",
    ),
)
_PRECEDENCE_ERRORS = (
    (
        _changed_many(
            (
                "http_io_timeout_seconds = 30",
                "http_io_timeout_seconds = 30\nunknown_server_a = true",
            ),
            (
                "request_timeout_seconds = 300",
                "request_timeout_seconds = 300\nunknown_runner = true",
            ),
        ),
        "provider configuration [server_a] contains 1 unexpected field",
    ),
    (
        _changed_many(
            ("request_timeout_seconds = 300", "request_timeout_seconds = true"),
            (
                "interpretation_timeout_seconds = 240",
                "interpretation_timeout_seconds = 240\nunknown_interpreter = true",
            ),
        ),
        "provider configuration [interpreter] contains 1 unexpected field",
    ),
    (
        _changed_many(
            ("turn_timeout_seconds = 60", "turn_timeout_seconds = 25"),
            ("drain_timeout_seconds = 330", "drain_timeout_seconds = 331"),
        ),
        "provider configuration shutdown drain exceeds its deployment maximum",
    ),
)
_FORBIDDEN_DECODE_EFFECTS = (
    "builtins.open",
    "os.open",
    "pathlib.Path.open",
    "pathlib.Path.read_bytes",
    "httpx.AsyncClient",
)


class DefaultProviderConfigV1Tests(unittest.TestCase):
    def test_rejects_non_bytes_with_exact_evidence(self) -> None:
        for decoder in (_decode, _decode_product):
            with self.subTest(decoder=decoder.__name__), self.assertRaises(
                ValueError
            ) as raised:
                decoder("not bytes")  # type: ignore[arg-type]
            self.assertEqual(
                str(raised.exception), "provider configuration must be bytes"
            )

    def test_preserves_exact_document_and_table_errors(self) -> None:
        self._assert_errors((*_DOCUMENT_ERRORS, *_TABLE_ERRORS))

    def test_preserves_exact_policy_errors(self) -> None:
        self._assert_errors(_POLICY_ERRORS)

    def test_preserves_deployed_multi_error_precedence(self) -> None:
        self._assert_errors(_PRECEDENCE_ERRORS)

    def test_enforces_the_deployment_drain_ceiling(self) -> None:
        for decoder in (_decode, _decode_product):
            with self.subTest(decoder=decoder.__name__), self.assertRaises(
                ValueError
            ) as raised:
                decoder(_EXAMPLE.encode("utf-8"), maximum_drain=329)
            self.assertEqual(
                str(raised.exception),
                "provider configuration shutdown drain exceeds its deployment maximum",
            )

    def test_decode_performs_no_io_or_activation(self) -> None:
        with ExitStack() as stack:
            prepare = stack.enter_context(
                patch.object(config_v1, "prepare_e01_binding")
            )
            for target in _FORBIDDEN_DECODE_EFFECTS:
                stack.enter_context(
                    patch(target, side_effect=AssertionError("decoder effect"))
                )
            plan = _decode(_EXAMPLE.encode("utf-8"))
        prepare.assert_not_called()

        lane, = plan.lanes
        self.assertEqual(plan.product_id, "default")
        self.assertEqual(plan.config_schema_id, "magnet.provider.process.config.v1")
        self.assertIs(lane.definition, E01_CAPABILITY)

    def test_decode_retains_exact_e01_policy(self) -> None:
        with patch.object(config_v1, "prepare_e01_binding") as prepare:
            plan = _decode(_EXAMPLE.encode("utf-8"))
        lane, = plan.lanes
        lane.prepare_binding(sentinel.contract)
        binding, contract = prepare.call_args.args
        self.assertIs(contract, sentinel.contract)
        self.assertEqual(_e01_policy_facts(binding), (45, 300, 25, 60, 240))

    def _assert_errors(self, cases: tuple[tuple[bytes, str], ...]) -> None:
        for decoder in (_decode, _decode_product):
            for raw, expected in cases:
                with self.subTest(
                    decoder=decoder.__name__, expected=expected
                ), self.assertRaises(ValueError) as raised:
                    decoder(raw)
                self.assertEqual(str(raised.exception), expected)


def _e01_policy_facts(binding: E01BindingConfig) -> tuple[float, ...]:
    runner = binding.runner
    interpreter = binding.interpreter
    return (
        runner.startup_timeout_seconds,
        runner.request_timeout_seconds,
        interpreter.call_policy.request_timeout_seconds,
        interpreter.call_policy.turn_timeout_seconds,
        interpreter.interpretation_timeout_seconds,
    )


if __name__ == "__main__":
    unittest.main()
