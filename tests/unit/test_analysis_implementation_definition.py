from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_implementation_definition import (
    AnalysisImplementationPreparationError,
    AnalysisImplementationDefinition,
    prepare_document_analysis_implementation,
)
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputFailureReason,
    LocalInputSnapshotError,
)


def _callable(*_args: object, **_kwargs: object) -> None:
    return None


def _definition(**changes: object) -> AnalysisImplementationDefinition:
    values = _definition_values()
    return AnalysisImplementationDefinition(
        **{**values, **changes}  # type: ignore[arg-type]
    )


def _definition_values() -> dict[str, object]:
    return {
        "identity": AnalysisImplementationIdentity(
            "fixture", "fixture_analysis", "fixture_runner", "fixture.runner.v1"
        ),
        "result_schema_id": "fixture.result.v1",
        "maximum_result_bytes": 1024,
        "failure_policy_path": Path("/reviewed/failure-policy.toml"),
        "parse_failure_policy": _callable,
        "terminal_state_slot": "terminal-intent.fixture.v1.json",
        "hello_description_path": Path("/reviewed/about/hello.md"),
    }


class AnalysisImplementationDefinitionTests(unittest.TestCase):
    def test_rejects_invalid_static_fields(self) -> None:
        for field, value in (
            ("terminal_state_slot", "../escape"),
            ("terminal_state_slot", "terminal-intent.fixture.v1"),
            ("terminal_state_slot", "terminal-intent.fixture.v1.json.lock"),
            ("terminal_state_slot", "terminal-intent.fixture.v1.json.pending"),
        ):
            with self.subTest(field=field), self.assertRaises(
                (TypeError, ValueError)
            ):
                _definition(**{field: value})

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
            "magnet_provider.analysis_implementation_definition."
            "read_bounded_regular_file",
            side_effect=LocalInputSnapshotError(LocalInputFailureReason.TOO_LARGE),
        ), self.assertRaises(AnalysisImplementationPreparationError) as raised:
            prepare_document_analysis_implementation(document, Mock())

        self.assertEqual(raised.exception.stage, "binding_document")
        self.assertEqual(raised.exception.reason, "too_large")

if __name__ == "__main__":
    unittest.main()
