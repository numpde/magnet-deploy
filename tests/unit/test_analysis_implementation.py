from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationPreparationError,
    AnalysisImplementationIdentity,
    prepare_document_analysis_implementation,
)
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
            runner_ref="a" + "1" * 127,
            runner_contract_id="a" + ".1" * 63 + "1",
        )
        self.assertEqual(len(identity.runner_contract_id), 128)

    def test_rejects_wrong_types_and_unreviewed_spellings(self) -> None:
        valid = _identity()
        for field, value in (
            ("implementation_ref", True),
            ("analysis_kind_ref", "two__segments"),
            ("runner_ref", "Runner"),
            ("runner_contract_id", "runner contract"),
            ("implementation_ref", "a" * 129),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(
                (TypeError, ValueError)
            ):
                values = {**_identity_values(valid), field: value}
                AnalysisImplementationIdentity(**values)


class AnalysisImplementationTests(unittest.TestCase):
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
        runner_ref="fixture_runner",
        runner_contract_id="fixture.runner.v1",
    )


def _implementation(**changes: object) -> AnalysisImplementation:
    values = {
        "identity": _identity(),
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
        "runner_ref": identity.runner_ref,
        "runner_contract_id": identity.runner_contract_id,
    }
