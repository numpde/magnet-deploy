from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationPreparationError,
    AnalysisImplementationIdentity,
    RunnerContractRequirement,
    is_implementation_ref,
    prepare_document_analysis_implementation,
)
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputFailureReason,
    LocalInputSnapshotError,
)

_ANALYSIS_KIND = "fixture_analysis"


class AnalysisImplementationIdentityTests(unittest.TestCase):
    def test_accepts_exact_bounded_identity_fields(self) -> None:
        identity = AnalysisImplementationIdentity(
            implementation_ref="a" + "1" * 127,
            analysis_kind_ref="a" + "1" * 127,
        )
        self.assertEqual(len(identity.implementation_ref), 128)

    def test_rejects_wrong_types_and_unreviewed_spellings(self) -> None:
        valid = _identity()
        for field, value in (
            ("implementation_ref", True),
            ("analysis_kind_ref", "two__segments"),
            ("implementation_ref", "a" * 129),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(
                (TypeError, ValueError)
            ):
                values = {**_identity_values(valid), field: value}
                AnalysisImplementationIdentity(**values)

    def test_identity_has_only_semantic_fields(self) -> None:
        self.assertEqual(
            tuple(AnalysisImplementationIdentity.__dataclass_fields__),
            ("implementation_ref", "analysis_kind_ref"),
        )

    def test_implementation_ref_predicate_uses_the_identity_contract(self) -> None:
        self.assertTrue(is_implementation_ref("fixture_1"))
        for value in (True, "", "Upper", "two__parts", "a" * 129):
            with self.subTest(value=value):
                self.assertFalse(is_implementation_ref(value))


class RunnerContractRequirementTests(unittest.TestCase):
    def test_accepts_one_complete_bounded_requirement(self) -> None:
        requirement = RunnerContractRequirement(
            runner_ref="a" + "1" * 127,
            runner_contract_id="a" + ".1" * 63 + "1",
        )

        self.assertEqual(len(requirement.runner_contract_id), 128)

    def test_rejects_invalid_or_incomplete_requirements(self) -> None:
        for field, value in (
            ("runner_ref", "Runner"),
            ("runner_contract_id", "runner contract"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                RunnerContractRequirement(
                    **{
                        "runner_ref": "fixture_runner",
                        "runner_contract_id": "fixture.runner.v1",
                        field: value,
                    }
                )
        with self.assertRaises(TypeError):
            RunnerContractRequirement(runner_ref="fixture_runner")  # type: ignore[call-arg]


class AnalysisImplementationTests(unittest.TestCase):
    def test_runner_requirement_is_explicitly_optional(self) -> None:
        self.assertIsNone(_implementation(runner_requirement=None).runner_requirement)
        requirement = RunnerContractRequirement(
            "fixture_runner", "fixture.runner.v1"
        )
        self.assertIs(
            _implementation(runner_requirement=requirement).runner_requirement,
            requirement,
        )

    def test_rejects_invalid_terminal_state_slot(self) -> None:
        for value in (
            "../escape",
            "terminal-intent.fixture.v1",
            "terminal-intent.fixture.v1.json.lock",
            "terminal-intent.fixture.v1.json.pending",
        ):
            with self.subTest(value=value), self.assertRaises(
                (TypeError, ValueError)
            ):
                _implementation(terminal_state_slot=value)

    def test_rejects_every_malformed_static_field(self) -> None:
        cases = (
            ("identity", object(), TypeError),
            ("runner_requirement", object(), TypeError),
            ("result_schema_id", "", ValueError),
            ("maximum_result_bytes", True, ValueError),
            ("maximum_result_bytes", 0, ValueError),
            (
                "maximum_result_bytes",
                MAX_CANONICAL_RESULT_BYTES + 1,
                ValueError,
            ),
            ("failure_policy_path", "/policy.toml", TypeError),
            ("failure_policy_path", Path("policy.toml"), ValueError),
            ("parse_failure_policy", None, TypeError),
            ("terminal_state_slot", "invalid", ValueError),
            ("hello_description_path", "/hello.md", TypeError),
            ("hello_description_path", Path("hello.md"), ValueError),
            ("prepare", None, TypeError),
        )
        for field, value, error_type in cases:
            with self.subTest(field=field, value=value), self.assertRaisesRegex(
                error_type, field
            ):
                _implementation(**{field: value})

    def test_valid_construction_performs_no_reads_or_callback_calls(self) -> None:
        parser = Mock()
        prepare = Mock()
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file"
        ) as read:
            implementation = _implementation(
                parse_failure_policy=parser,
                prepare=prepare,
            )

        self.assertIs(implementation.parse_failure_policy, parser)
        self.assertIs(implementation.prepare, prepare)
        read.assert_not_called()
        parser.assert_not_called()
        prepare.assert_not_called()


class AnalysisImplementationPreparationErrorTests(unittest.TestCase):
    def test_rejects_unrenderable_evidence(self) -> None:
        invalid = ("", "Upper", "two words", "line\nbreak", "a" * 65)
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                AnalysisImplementationPreparationError(
                    stage=value,
                    reason="invalid_configuration",
                )
            with self.subTest(value=value), self.assertRaises(ValueError):
                AnalysisImplementationPreparationError(
                    stage="endpoint_specs",
                    reason=value,
                )

    def test_document_preparer_exports_only_closed_mechanical_reason(self) -> None:
        document = LocalDocumentSpec(Path("/config/binding.toml"), 64)
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            side_effect=LocalInputSnapshotError(LocalInputFailureReason.TOO_LARGE),
        ), self.assertRaises(AnalysisImplementationPreparationError) as raised:
            prepare_document_analysis_implementation(document, Mock())

        self.assertEqual(raised.exception.stage, "binding_document")
        self.assertEqual(raised.exception.reason, "too_large")


def _identity() -> AnalysisImplementationIdentity:
    return AnalysisImplementationIdentity(
        implementation_ref="fixture",
        analysis_kind_ref=_ANALYSIS_KIND,
    )


def _implementation(**changes: object) -> AnalysisImplementation:
    values = {
        "identity": _identity(),
        "runner_requirement": None,
        "result_schema_id": "fixture.result.v1",
        "maximum_result_bytes": 1024,
        "failure_policy_path": Path("/reviewed/failure-policy.toml"),
        "parse_failure_policy": Mock(),
        "terminal_state_slot": "terminal-intent.fixture.v1.json",
        "hello_description_path": Path("/reviewed/about/hello.md"),
        "prepare": Mock(),
    }
    return AnalysisImplementation(**{**values, **changes})


def _identity_values(identity: AnalysisImplementationIdentity) -> dict[str, object]:
    return {
        "implementation_ref": identity.implementation_ref,
        "analysis_kind_ref": identity.analysis_kind_ref,
    }
