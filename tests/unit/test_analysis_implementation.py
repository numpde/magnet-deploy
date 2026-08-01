from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationPreparationError,
    BoundAnalysisImplementation,
    AnalysisImplementationIdentity,
    NamedAnalysisRuntimeOwner,
    prepare_document_analysis_implementation,
)
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputFailureReason,
    LocalInputSnapshotError,
)

_ANALYSIS_KIND = "fixture_analysis"


class _Processor:
    def __init__(self, analysis_kind_ref: object = _ANALYSIS_KIND) -> None:
        self.analysis_kind_ref = analysis_kind_ref


class _Runtime:
    def __init__(
        self,
        processor: object | None = None,
    ) -> None:
        self.processor = _Processor() if processor is None else processor
        self.interrupts = 0
        self.closes = 0

    async def interrupt(self) -> None:
        self.interrupts += 1

    async def aclose(self) -> None:
        self.closes += 1


class _ChangingProcessorRuntime(_Runtime):
    def __init__(self) -> None:
        self.processors = (_Processor(), _Processor("other_analysis"))
        self.reads = 0
        self.interrupts = 0
        self.closes = 0

    @property
    def processor(self) -> _Processor:
        processor = self.processors[min(self.reads, 1)]
        self.reads += 1
        return processor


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


class BoundAnalysisImplementationTests(unittest.IsolatedAsyncioTestCase):
    def test_rejects_kind_mismatch_without_claiming_cleanup(self) -> None:
        for authority_kind, processor_kind in (
            ("other_analysis", _ANALYSIS_KIND),
            (_ANALYSIS_KIND, "other_analysis"),
        ):
            runtime = _Runtime(_Processor(processor_kind))
            with self.subTest(
                authority_kind=authority_kind,
                processor_kind=processor_kind,
            ), self.assertRaisesRegex(ValueError, "analysis kind"):
                BoundAnalysisImplementation(
                    _authority(authority_kind), _owner(runtime)
                )
            self.assertEqual((runtime.interrupts, runtime.closes), (0, 0))

    def test_retains_the_processor_validated_during_binding(self) -> None:
        runtime = _ChangingProcessorRuntime()
        binding = BoundAnalysisImplementation(_authority(), _owner(runtime))

        self.assertIs(binding.processor, runtime.processors[0])
        self.assertIs(runtime.processor, runtime.processors[1])

class NamedAnalysisRuntimeOwnerTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_cleanup_ports(self) -> None:
        for port in ("interrupt", "aclose"):
            with self.subTest(port=port):
                runtime = _Runtime()
                setattr(runtime, port, None)
                with self.assertRaisesRegex(TypeError, f"runtime.{port}"):
                    _owner(runtime)

    async def test_retains_identity_name_and_delegates_cleanup(self) -> None:
        runtime = _Runtime()
        owner = _owner(runtime)

        await owner.interrupt()
        await owner.aclose()

        self.assertEqual((runtime.interrupts, runtime.closes), (1, 1))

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


def _owner(
    runtime: object,
    identity: AnalysisImplementationIdentity | None = None,
) -> NamedAnalysisRuntimeOwner:
    return NamedAnalysisRuntimeOwner(
        _identity() if identity is None else identity,
        runtime,
    )


def _identity_values(identity: AnalysisImplementationIdentity) -> dict[str, object]:
    return {
        "implementation_ref": identity.implementation_ref,
        "analysis_kind_ref": identity.analysis_kind_ref,
        "runner_ref": identity.runner_ref,
        "runner_contract_id": identity.runner_contract_id,
    }


def _authority(analysis_kind_ref: str = _ANALYSIS_KIND) -> RunAuthority:
    generation = RunGenerationIdentity(
        provider_ref="provider:nmr-core",
        analysis_kind_ref=analysis_kind_ref,
        generation_id="fixture",
        scope=CreatedAtWindow(datetime(2026, 7, 26, tzinfo=UTC)),
    )
    return RunAuthority(
        generation=generation,
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
    )
