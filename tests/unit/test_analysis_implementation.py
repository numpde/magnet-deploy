from __future__ import annotations

from datetime import UTC, datetime
import unittest

from magnet_provider.analysis_implementation import (
    BoundAnalysisImplementation,
    AnalysisImplementationIdentity,
    NamedAnalysisRuntimeOwner,
)
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity

_ANALYSIS_KIND = "fixture_analysis"


class _Processor:
    def __init__(self, analysis_kind_ref: object = _ANALYSIS_KIND) -> None:
        self.analysis_kind_ref = analysis_kind_ref


class _Runtime:
    def __init__(
        self,
        processor: object | None = None,
        *,
        runner_ref: object = "fixture_runner",
        runner_contract_id: object = "fixture.runner.v1",
    ) -> None:
        self.processor = _Processor() if processor is None else processor
        self.runner_ref = runner_ref
        self.runner_contract_id = runner_contract_id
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
        self.runner_ref = "fixture_runner"
        self.runner_contract_id = "fixture.runner.v1"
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
                AnalysisImplementationIdentity(**values)  # type: ignore[arg-type]

class BoundAnalysisImplementationTests(unittest.IsolatedAsyncioTestCase):
    def test_exposes_one_exact_runtime_owner(self) -> None:
        runtime = _Runtime()
        authority = _authority()
        owner = _owner(runtime)
        binding = BoundAnalysisImplementation(authority, owner)
        self.assertIs(binding.authority, authority)
        self.assertIs(binding.runtime_owner, owner)
        self.assertIs(binding.identity, owner.identity)
        self.assertIs(binding.processor, runtime.processor)

        self.assertEqual((runtime.interrupts, runtime.closes), (0, 0))

    def test_rejects_kind_mismatch_without_claiming_cleanup(self) -> None:
        for authority_kind, processor_kind in (
            ("other_analysis", _ANALYSIS_KIND),
            (_ANALYSIS_KIND, "other_analysis"),
            (_ANALYSIS_KIND, "two__segments"),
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

    def test_rejects_runtime_runner_identity_mismatch(self) -> None:
        for runtime, reason in (
            (_Runtime(runner_ref="other_runner"), "runner ref"),
            (_Runtime(runner_contract_id="other.runner.v1"), "runner contract"),
            (_Runtime(runner_ref=True), "runtime.runner_ref"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                (TypeError, ValueError), reason
            ):
                BoundAnalysisImplementation(_authority(), _owner(runtime))

    def test_retains_the_processor_validated_during_binding(self) -> None:
        runtime = _ChangingProcessorRuntime()
        binding = BoundAnalysisImplementation(_authority(), _owner(runtime))

        self.assertIs(binding.processor, runtime.processors[0])
        self.assertIs(runtime.processor, runtime.processors[1])

class NamedAnalysisRuntimeOwnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_retains_identity_name_and_delegates_cleanup(self) -> None:
        runtime = _Runtime()
        owner = _owner(runtime)

        await owner.interrupt()
        await owner.aclose()

        self.assertIs(owner.owner, runtime)
        self.assertEqual((runtime.interrupts, runtime.closes), (1, 1))

def _identity() -> AnalysisImplementationIdentity:
    return AnalysisImplementationIdentity(
        implementation_ref="fixture",
        analysis_kind_ref=_ANALYSIS_KIND,
        runner_ref="fixture_runner",
        runner_contract_id="fixture.runner.v1",
    )


def _owner(
    runtime: object,
    identity: AnalysisImplementationIdentity | None = None,
) -> NamedAnalysisRuntimeOwner:
    return NamedAnalysisRuntimeOwner(
        _identity() if identity is None else identity,
        runtime,  # type: ignore[arg-type]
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
