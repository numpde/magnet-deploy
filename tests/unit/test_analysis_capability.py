from __future__ import annotations

from datetime import UTC, datetime
import re
import unittest

from magnet_provider.analysis_capability import (
    BoundAnalysisCapability,
    CapabilityIdentity,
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


class _ObservedRunnerRuntime(_Runtime):
    def __init__(self) -> None:
        self.processor = _Processor()
        self.runner_contract_id = "fixture.runner.v1"
        self.runner_ref_reads = 0
        self.interrupts = 0
        self.closes = 0

    @property
    def runner_ref(self) -> str:
        self.runner_ref_reads += 1
        return "fixture_runner"


class CapabilityIdentityTests(unittest.TestCase):
    def test_accepts_exact_bounded_identity_fields(self) -> None:
        identity = CapabilityIdentity(
            key="a" + "1" * 127,
            analysis_kind_ref="a" + "1" * 127,
            runner_ref="a" + "1" * 127,
            runner_contract_id="a" + ".1" * 63 + "1",
        )
        self.assertEqual(len(identity.runner_contract_id), 128)

    def test_runner_ref_is_a_bounded_subset_of_operator_selector(self) -> None:
        identity = CapabilityIdentity(
            key="fixture",
            analysis_kind_ref=_ANALYSIS_KIND,
            runner_ref="1fixture__runner_",
            runner_contract_id="fixture.runner.v1",
        )
        self.assertIsNotNone(
            re.fullmatch(r"[a-z0-9][a-z0-9_]*", identity.runner_ref)
        )

    def test_rejects_wrong_types_and_unreviewed_spellings(self) -> None:
        valid = _identity()
        for field, value in (
            ("key", True),
            ("analysis_kind_ref", "two__segments"),
            ("runner_ref", "Runner"),
            ("runner_contract_id", "runner contract"),
            ("key", "a" * 129),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(
                (TypeError, ValueError)
            ):
                CapabilityIdentity(
                    **{**_identity_values(valid), field: value}  # type: ignore[arg-type]
                )

    def test_rejects_identity_subclass(self) -> None:
        class IdentitySubclass(CapabilityIdentity):
            pass

        with self.assertRaisesRegex(TypeError, "exact CapabilityIdentity"):
            IdentitySubclass(
                "fixture", _ANALYSIS_KIND, "fixture_runner", "fixture.runner.v1"
            )


class BoundAnalysisCapabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_exposes_and_delegates_one_exact_runtime(self) -> None:
        runtime = _Runtime()
        authority = _authority()
        binding = BoundAnalysisCapability(_identity(), authority, runtime)
        self.assertIs(binding.authority, authority)
        self.assertIs(binding.runtime, runtime)
        self.assertIs(binding.processor, runtime.processor)

        await binding.interrupt()
        await binding.aclose()
        self.assertEqual((runtime.interrupts, runtime.closes), (1, 1))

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
                BoundAnalysisCapability(
                    _identity(), _authority(authority_kind), runtime
                )
            self.assertEqual((runtime.interrupts, runtime.closes), (0, 0))

    def test_rejects_wrong_binding_member_types(self) -> None:
        for identity, authority, runtime, reason in (
            (object(), _authority(), _Runtime(), "identity"),
            (_identity(), object(), _Runtime(), "authority"),
            (_identity(), _authority(), object(), "runtime.interrupt"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                TypeError, reason
            ):
                BoundAnalysisCapability(
                    identity, authority, runtime  # type: ignore[arg-type]
                )

    def test_rejects_binding_subclass(self) -> None:
        class BindingSubclass(BoundAnalysisCapability):
            pass

        with self.assertRaisesRegex(TypeError, "exact BoundAnalysisCapability"):
            BindingSubclass(_identity(), _authority(), _Runtime())

    def test_rejects_runtime_runner_identity_mismatch(self) -> None:
        for runtime, reason in (
            (_Runtime(runner_ref="other_runner"), "runner ref"),
            (_Runtime(runner_contract_id="other.runner.v1"), "runner contract"),
            (_Runtime(runner_ref=True), "runtime.runner_ref"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(
                (TypeError, ValueError), reason
            ):
                BoundAnalysisCapability(_identity(), _authority(), runtime)

    def test_retains_the_processor_validated_during_binding(self) -> None:
        runtime = _ChangingProcessorRuntime()
        binding = BoundAnalysisCapability(_identity(), _authority(), runtime)

        self.assertIs(binding.processor, runtime.processors[0])
        self.assertIs(runtime.processor, runtime.processors[1])

    def test_observes_each_runtime_runner_fact_once(self) -> None:
        runtime = _ObservedRunnerRuntime()
        BoundAnalysisCapability(_identity(), _authority(), runtime)

        self.assertEqual(runtime.runner_ref_reads, 1)


def _identity() -> CapabilityIdentity:
    return CapabilityIdentity(
        key="fixture",
        analysis_kind_ref=_ANALYSIS_KIND,
        runner_ref="fixture_runner",
        runner_contract_id="fixture.runner.v1",
    )


def _identity_values(identity: CapabilityIdentity) -> dict[str, object]:
    return {
        "key": identity.key,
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
