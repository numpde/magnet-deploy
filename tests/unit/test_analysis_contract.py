"""Prove the stable contract shared by processors and lifecycle control."""

from __future__ import annotations

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

from dataclasses import fields
from datetime import UTC, datetime
from hashlib import sha256
from typing import get_args
import unittest

from magnet_provider.analysis_contract import (
    AnalysisContractError,
    AnalysisFailed,
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisIndeterminate,
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ClassifiedAnalysisFailure,
    ReportedFailurePublication,
    RunAuthority,
    require_provider_analysis_processor,
)
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
    prepare_attempt_progress,
)
from provider_core.job_input import VerifiedJobInput
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ANALYSIS_KIND_REF = "fixture_analysis"
_RESULT_SCHEMA_ID = "test.fixture.result.v1"
_FAILURE_KIND = "fixture_failure"
_FAILURE_CODE = "fixture_failed"
_FAILURE_MESSAGE = "The fixture could not complete the analysis."


class _Processor:
    analysis_kind_ref = _ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        del request, progress
        return AnalysisIndeterminate()


class AnalysisValueTests(unittest.TestCase):
    def test_dataclass_fields_and_constructor_posture_are_exact(self) -> None:
        expected_fields = {
            ClassifiedAnalysisFailure: ("kind", "reported_message"),
            AnalysisFailed: ("failure_code", "failure_message"),
            AnalysisSucceeded: ("result_schema_id", "canonical_result"),
            AnalysisIndeterminate: (),
            AnalysisUnavailable: ("kind",),
            ReportedFailurePublication: ("failure_code",),
            AnalysisFailureRule: ("kind", "publication"),
            AnalysisFailurePolicy: ("rules",),
            RunAuthority: (
                "generation",
                "result_schema_id",
                "maximum_result_bytes",
                "failure_policy",
            ),
            AnalysisRequest: ("provider_attempt_key", "job_input"),
        }

        for value_type, names in expected_fields.items():
            with self.subTest(value_type=value_type.__name__):
                value_fields = fields(value_type)
                self.assertEqual(
                    tuple(field.name for field in value_fields),
                    names,
                )
                self.assertTrue(value_type.__dataclass_params__.frozen)
                self.assertEqual(value_type.__slots__, names)
                self.assertFalse(any(field.kw_only for field in value_fields))

    def test_error_retains_one_closed_reason(self) -> None:
        error = AnalysisContractError("result_schema_id")

        self.assertEqual(error.reason, "result_schema_id")
        self.assertEqual(
            str(error),
            "analysis contract rejected: result_schema_id",
        )

    def test_request_and_outcome_vocabulary_retain_exact_shape(self) -> None:
        request = AnalysisRequest(_ATTEMPT_KEY, _job_input())

        self.assertEqual(request.provider_attempt_key, _ATTEMPT_KEY)
        self.assertEqual(
            get_args(AnalysisOutcome),
            (
                AnalysisSucceeded,
                ClassifiedAnalysisFailure,
                AnalysisIndeterminate,
                AnalysisUnavailable,
            ),
        )

    def test_request_rejects_invalid_attempt_key_and_input_carrier(self) -> None:
        for attempt_key, job_input, reason in (
            ("bad key", _job_input(), "provider_attempt_key"),
            (_ATTEMPT_KEY, object(), "verified_job_input_type"),
        ):
            with self.subTest(reason=reason), self.assertRaises(
                AnalysisContractError
            ) as caught:
                AnalysisRequest(attempt_key, job_input)  # type: ignore[arg-type]
            self.assertEqual(caught.exception.reason, reason)

    def test_success_and_failure_values_keep_closed_validation(self) -> None:
        self.assertEqual(
            AnalysisSucceeded(_RESULT_SCHEMA_ID, b"{}").canonical_result,
            b"{}",
        )
        self.assertEqual(
            AnalysisFailed(_FAILURE_CODE, _FAILURE_MESSAGE).failure_code,
            _FAILURE_CODE,
        )
        self.assertEqual(
            ClassifiedAnalysisFailure(_FAILURE_KIND).kind,
            _FAILURE_KIND,
        )
        cases = (
            (lambda: AnalysisSucceeded("", b"{}"), "result_schema_id"),
            (
                lambda: AnalysisSucceeded(_RESULT_SCHEMA_ID, b""),
                "invalid_analysis_result",
            ),
            (
                lambda: AnalysisFailed("bad code", _FAILURE_MESSAGE),
                "invalid_analysis_failure",
            ),
            (
                lambda: ClassifiedAnalysisFailure("bad-kind"),
                "invalid_classified_analysis_failure",
            ),
        )
        for construct, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(
                AnalysisContractError
            ) as caught:
                construct()
            self.assertEqual(caught.exception.reason, reason)

    def test_unavailability_is_exactly_the_progress_condition_vocabulary(
        self,
    ) -> None:
        for kind in (
            "a",
            "interpreter_unavailable",
            "a0_b1_c2",
            "x" * 128,
        ):
            with self.subTest(kind=kind):
                unavailable = AnalysisUnavailable(kind)
                command = prepare_attempt_progress(
                    execution_attempt_ref="execution_attempt:sha256:" + "2" * 64,
                    phase=AttemptProgressPhase.PREPARING,
                    condition_code=unavailable.kind,
                )
                self.assertEqual(command.condition_code, unavailable.kind)

        for kind in (
            "",
            "bad-kind",
            "UPPER",
            "two__segments",
            "trailing_",
            "x" * 129,
            1,
        ):
            with self.subTest(kind=kind), self.assertRaises(
                AnalysisContractError
            ) as caught:
                AnalysisUnavailable(kind)  # type: ignore[arg-type]
            self.assertEqual(
                caught.exception.reason,
                "invalid_analysis_unavailability",
            )


class AnalysisFailurePolicyTests(unittest.TestCase):
    def test_resolves_fixed_reported_and_local_publication(self) -> None:
        fixed = AnalysisFailed(_FAILURE_CODE, _FAILURE_MESSAGE)
        policy = AnalysisFailurePolicy(
            (
                AnalysisFailureRule("fixed", fixed),
                AnalysisFailureRule(
                    "reported",
                    ReportedFailurePublication(_FAILURE_CODE),
                ),
                AnalysisFailureRule("local", None),
            )
        )

        self.assertIs(
            policy.resolve(ClassifiedAnalysisFailure("fixed")),
            fixed,
        )
        self.assertEqual(
            policy.resolve(
                ClassifiedAnalysisFailure("reported", "Reported detail.")
            ),
            AnalysisFailed(_FAILURE_CODE, "Reported detail."),
        )
        self.assertIsNone(policy.resolve(ClassifiedAnalysisFailure("local")))

    def test_resolution_rejects_unknown_kind_and_missing_reported_message(
        self,
    ) -> None:
        policy = AnalysisFailurePolicy(
            (
                AnalysisFailureRule(
                    "reported",
                    ReportedFailurePublication(_FAILURE_CODE),
                ),
            )
        )
        for failure, reason in (
            (
                ClassifiedAnalysisFailure("unknown"),
                "analysis_failure_kind_unknown",
            ),
            (
                ClassifiedAnalysisFailure("reported"),
                "analysis_failure_message_missing",
            ),
        ):
            with self.subTest(reason=reason), self.assertRaises(
                AnalysisContractError
            ) as caught:
                policy.resolve(failure)
            self.assertEqual(caught.exception.reason, reason)

    def test_policy_carriers_reject_invalid_shape_and_duplicates(self) -> None:
        rule = AnalysisFailureRule(_FAILURE_KIND, None)
        cases = (
            (
                lambda: ReportedFailurePublication("bad code"),
                "invalid_reported_failure_publication",
            ),
            (
                lambda: AnalysisFailureRule("bad-kind", None),
                "invalid_analysis_failure_rule",
            ),
            (
                lambda: AnalysisFailureRule(_FAILURE_KIND, object()),
                "invalid_analysis_failure_publication",
            ),
            (
                lambda: AnalysisFailurePolicy([]),
                "analysis_failure_policy_type",
            ),
            (
                lambda: AnalysisFailurePolicy(()),
                "analysis_failure_policy_rules",
            ),
            (
                lambda: AnalysisFailurePolicy((object(),)),
                "analysis_failure_policy_rules",
            ),
            (
                lambda: AnalysisFailurePolicy((rule, rule)),
                "analysis_failure_policy_duplicate_kind",
            ),
        )
        for construct, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(
                AnalysisContractError
            ) as caught:
                construct()  # type: ignore[operator]
            self.assertEqual(caught.exception.reason, reason)


class RunAuthorityTests(unittest.TestCase):
    def test_respects_the_terminal_transport_envelope(self) -> None:
        policy = _failure_policy()
        authority = RunAuthority(
            generation=_generation(),
            result_schema_id=_RESULT_SCHEMA_ID,
            maximum_result_bytes=MAX_CANONICAL_RESULT_BYTES,
            failure_policy=policy,
        )

        self.assertEqual(
            authority.maximum_result_bytes,
            MAX_CANONICAL_RESULT_BYTES,
        )
        for changes, reason in (
            ({"generation": object()}, "run_generation_type"),
            ({"result_schema_id": ""}, "result_schema_id"),
            (
                {"maximum_result_bytes": MAX_CANONICAL_RESULT_BYTES + 1},
                "maximum_result_bytes",
            ),
            ({"failure_policy": object()}, "analysis_failure_policy_type"),
        ):
            values = {
                "generation": _generation(),
                "result_schema_id": _RESULT_SCHEMA_ID,
                "maximum_result_bytes": MAX_CANONICAL_RESULT_BYTES,
                "failure_policy": policy,
            }
            with self.subTest(reason=reason), self.assertRaises(
                AnalysisContractError
            ) as caught:
                RunAuthority(**(values | changes))  # type: ignore[arg-type]
            self.assertEqual(caught.exception.reason, reason)


class ProcessorPortTests(unittest.TestCase):
    def test_validator_returns_the_exact_processor_without_invocation(self) -> None:
        processor = _Processor()

        validated = require_provider_analysis_processor(processor)

        self.assertIs(validated, processor)

    def test_validator_rejects_each_missing_or_noncallable_port(self) -> None:
        for value, port in (
            (object(), "ensure_ready"),
            (
                type(
                    "NoReady",
                    (),
                    {"ensure_ready": None, "process": lambda: None},
                )(),
                "ensure_ready",
            ),
            (type("NoProcess", (), {"ensure_ready": lambda: None})(), "process"),
            (
                type(
                    "BadProcess",
                    (),
                    {"ensure_ready": lambda: None, "process": None},
                )(),
                "process",
            ),
        ):
            with self.subTest(port=port), self.assertRaisesRegex(TypeError, port):
                require_provider_analysis_processor(value)


def _generation() -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref="provider:fixture",
        analysis_kind_ref=_ANALYSIS_KIND_REF,
        generation_id="fixture-generation",
        scope=CreatedAtWindow(
            not_before=datetime(2026, 8, 3, tzinfo=UTC),
        ),
    )


def _failure_policy() -> AnalysisFailurePolicy:
    return AnalysisFailurePolicy((AnalysisFailureRule(_FAILURE_KIND, None),))


def _job_input() -> VerifiedJobInput:
    exact = b"fixture input"
    return VerifiedJobInput(
        identity=FeedInputFacts(
            job_ref="job:fixture",
            input_schema_id=INPUT_SCHEMA,
            input_fingerprint="sha256:" + sha256(exact).hexdigest(),
            input_byte_length=len(exact),
        ),
        specification_bytes=exact,
    )
