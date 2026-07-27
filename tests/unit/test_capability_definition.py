from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityPreparationError,
    CapabilityDefinition,
    PreparedCapabilityBinding,
    prepare_document_capability_binding,
)
from magnet_provider.controller import AnalysisFailurePolicy, AnalysisFailureRule
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputFailureReason,
    LocalInputSnapshotError,
)


_FAILURE_POLICY = AnalysisFailurePolicy(
    (AnalysisFailureRule("fixture_failure", None),)
)


def _callable(*_args: object, **_kwargs: object) -> None:
    return None


def _definition(**changes: object) -> CapabilityDefinition:
    values = _definition_values()
    return CapabilityDefinition(**{**values, **changes})  # type: ignore[arg-type]


def _definition_values() -> dict[str, object]:
    return {
        "identity": CapabilityIdentity(
            "fixture", "fixture_analysis", "fixture_runner", "fixture.runner.v1"
        ),
        "result_schema_id": "fixture.result.v1",
        "maximum_result_bytes": 1024,
        "failure_policy_path": Path("/reviewed/failure-policy.toml"),
        "parse_failure_policy": _callable,
        "terminal_state_slot": "terminal-intent.fixture.v1.json",
    }


class CapabilityDefinitionTests(unittest.TestCase):
    def test_retains_one_immutable_static_definition(self) -> None:
        definition = _definition(
            maximum_result_bytes=MAX_CANONICAL_RESULT_BYTES,
        )

        self.assertEqual(
            definition.terminal_state_slot,
            "terminal-intent.fixture.v1.json",
        )
        with self.assertRaises(FrozenInstanceError):
            definition.terminal_state_slot = "other"  # type: ignore[misc]

    def test_rejects_invalid_static_fields(self) -> None:
        for field, value in (
            ("identity", object()),
            ("result_schema_id", ""),
            ("maximum_result_bytes", True),
            ("maximum_result_bytes", MAX_CANONICAL_RESULT_BYTES + 1),
            ("failure_policy_path", "/not/a/path"),
            ("failure_policy_path", Path("relative-policy.toml")),
            ("terminal_state_slot", "../escape"),
            ("terminal_state_slot", "terminal-intent.fixture.v1"),
            ("terminal_state_slot", "terminal-intent.fixture.v1.json.lock"),
            ("terminal_state_slot", "terminal-intent.fixture.v1.json.pending"),
        ):
            with self.subTest(field=field), self.assertRaises(
                (TypeError, ValueError)
            ):
                _definition(**{field: value})

    def test_rejects_non_callable_hooks(self) -> None:
        with self.assertRaises(TypeError):
            _definition(parse_failure_policy=object())

    def test_rejects_definition_subclass(self) -> None:
        class DefinitionSubclass(CapabilityDefinition):
            pass

        with self.assertRaisesRegex(TypeError, "exact CapabilityDefinition"):
            DefinitionSubclass(**_definition_values())  # type: ignore[arg-type]


class CapabilityPreparationErrorTests(unittest.TestCase):
    def test_retains_bounded_binding_owned_evidence(self) -> None:
        error = CapabilityPreparationError("endpoint_specs", "invalid_configuration")

        self.assertEqual(error.stage, "endpoint_specs")
        self.assertEqual(error.reason, "invalid_configuration")

    def test_rejects_unrenderable_evidence(self) -> None:
        invalid = ("", "Upper", "two words", "line\nbreak", "a" * 65)
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                CapabilityPreparationError(value, "invalid_configuration")
            with self.subTest(value=value), self.assertRaises(ValueError):
                CapabilityPreparationError("endpoint_specs", value)

    def test_document_preparer_separates_mechanical_read_from_meaning(self) -> None:
        contract = AnalysisContract(
            result_schema_id="fixture.result.v1",
            maximum_result_bytes=1024,
            failure_policy=_FAILURE_POLICY,
        )
        prepared = Mock(spec=PreparedCapabilityBinding)
        prepare = Mock(return_value=prepared)
        document = LocalDocumentSpec(Path("/config/binding.toml"), 64)
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            return_value=b"binding bytes",
        ) as read:
            result = prepare_document_capability_binding(document, prepare, contract)

        self.assertIs(result, prepared)
        read.assert_called_once_with(document.path, maximum_bytes=64)
        prepare.assert_called_once_with(b"binding bytes", contract)

    def test_document_preparer_exports_only_closed_mechanical_reason(self) -> None:
        document = LocalDocumentSpec(Path("/config/binding.toml"), 64)
        with patch(
            "magnet_provider.capability_definition.read_bounded_regular_file",
            side_effect=LocalInputSnapshotError(LocalInputFailureReason.TOO_LARGE),
        ), self.assertRaises(CapabilityPreparationError) as raised:
            prepare_document_capability_binding(document, Mock(), Mock())

        self.assertEqual(raised.exception.stage, "binding_document")
        self.assertEqual(raised.exception.reason, "too_large")


class PreparedCapabilityBindingTests(unittest.TestCase):
    def test_retains_one_exact_contract_and_resource_plan(self) -> None:
        contract = AnalysisContract(
            result_schema_id="fixture.result.v1",
            maximum_result_bytes=1024,
            failure_policy=_FAILURE_POLICY,
        )
        prepared = PreparedCapabilityBinding(
            identity=CapabilityIdentity(
                "fixture",
                "fixture_analysis",
                "fixture_runner",
                "fixture.runner.v1",
            ),
            analysis_contract=contract,
            construct_runtime=_callable,
            prepare_runtime=_callable,
        )

        self.assertIs(prepared.analysis_contract, contract)
        with self.assertRaises(FrozenInstanceError):
            prepared.analysis_contract = contract  # type: ignore[misc]

    def test_rejects_invalid_contract_members(self) -> None:
        with self.assertRaises((TypeError, ValueError)):
            AnalysisContract(
                result_schema_id="",
                maximum_result_bytes=1024,
                failure_policy=_FAILURE_POLICY,
            )
        with self.assertRaises(TypeError):
            AnalysisContract(  # type: ignore[arg-type]
                result_schema_id="fixture.result.v1",
                maximum_result_bytes=1024,
                failure_policy=object(),
            )

    def test_rejects_invalid_prepared_members(self) -> None:
        identity = CapabilityIdentity(
            "fixture", "fixture_analysis", "fixture_runner", "fixture.runner.v1"
        )
        contract = AnalysisContract(
            result_schema_id="fixture.result.v1",
            maximum_result_bytes=1024,
            failure_policy=_FAILURE_POLICY,
        )
        for changes in (
            {"identity": object()},
            {"analysis_contract": object()},
            {"construct_runtime": object()},
            {"prepare_runtime": object()},
        ):
            values = {
                "identity": identity,
                "analysis_contract": contract,
                "construct_runtime": _callable,
                "prepare_runtime": _callable,
                **changes,
            }
            with self.subTest(changes=changes), self.assertRaises(TypeError):
                PreparedCapabilityBinding(**values)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
