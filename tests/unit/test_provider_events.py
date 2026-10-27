from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime
from enum import Enum, StrEnum
import inspect
import unittest

import magnet_provider.provider_events as events


_AT = datetime(2026, 8, 3, 10, 11, 12, 123000, tzinfo=UTC)
_AT_TEXT = "2026-08-03T10:11:12.123000Z"


class _Phase(StrEnum):
    PREPARING = "preparing"
    REPLAYED = "replayed_terminal"
    PROTOCOL = "unexpected_response"


class _NumericEnum(Enum):
    VALUE = 1


class _DatetimeSubclass(datetime):
    pass


class _StringSubclass(str):
    pass


class _TupleSubclass(tuple):
    pass


_EVENT_CASES = (
    (events.TerminalHandoffRetry(
        provider_attempt_key="attempt-key", execution_attempt_ref="execution:one",
        retry_interval_seconds="1.5", detail="Intake is unavailable.",
    ), "provider_event='terminal_handoff_retry'; provider_attempt_key='attempt-key'; "
       "execution_attempt_ref='execution:one'; retry_interval_seconds='1.5'; detail='Intake is unavailable.'"),
    *tuple(
        (event_type(
            provider_attempt_key="attempt-key", execution_attempt_ref="execution:one",
            terminal_command_sha256="sha256:digest", detail="Intake is unavailable.",
        ), f"provider_event='{code}'; provider_attempt_key='attempt-key'; "
           "execution_attempt_ref='execution:one'; terminal_command_sha256='sha256:digest'; "
           "detail='Intake is unavailable.'")
        for event_type, code in (
            (events.TerminalHandoffFailed, "terminal_handoff_failed"),
            (events.TerminalHandoffDelayed, "terminal_handoff_delayed"),
        )
    ),
    (events.TerminalHandoffAccepted(
        provider_attempt_key="attempt-key", execution_attempt_ref="execution:one",
        terminal_command_sha256="sha256:digest", operation="complete",
    ), "provider_event='terminal_handoff_accepted'; provider_attempt_key='attempt-key'; "
       "execution_attempt_ref='execution:one'; terminal_command_sha256='sha256:digest'; operation='complete'"),
    (
        events.ProviderEndpointProblemDiagnostic(
            operation="execution_attempt_start",
            http_status=503,
            problem_code="upstream_unavailable",
            problem_detail="line one\nline two",
        ),
        "provider_event='provider_endpoint_problem_diagnostic'; http_status=503; "
        "operation='execution_attempt_start'; "
        "api_problem_diagnostic.code='upstream_unavailable'; "
        "api_problem_diagnostic.detail='line one\\nline two'",
    ),
    (
        events.InterpreterEndpointFailed(
            configuration_id="remote",
            failure_kind="transport",
            failure_reason="unavailable",
        ),
        "interpreter_event='endpoint_failed'; configuration_id='remote'; "
        "failure_kind='transport'; failure_reason='unavailable'",
    ),
    (
        events.ProgressUnconfirmed(
            bound_provider_attempt_key="attempt-key",
            bound_execution_attempt_ref="execution:one",
            phase=_Phase.PREPARING,
            delivery_condition_code=None,
            reason="attempt_not_found",
        ),
        "provider_event='progress_unconfirmed'; "
        "self.provider_attempt_key='attempt-key'; "
        "self.execution_attempt_ref='execution:one'; "
        "command.phase.value='preparing'; command.condition_code=None; "
        "reason='attempt_not_found'",
    ),
    (
        events.CleanupFailed(operation="server_http_close"),
        "provider_event='cleanup_failed'; operation='server_http_close'",
    ),
    (
        events.AttemptObservationFailed(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            reason="unavailable_too_long",
        ),
        "provider_event='attempt_observation_failed'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "exc.reason='unavailable_too_long'",
    ),
    (
        events.AttemptObservationReadFailed(
            provider_attempt_key="attempt-key", execution_attempt_ref="execution:one",
            detail="Cannot read the Attempt.",
        ),
        "provider_event='attempt_observation_read_failed'; provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; detail='Cannot read the Attempt.'",
    ),
    (
        events.AnalysisFailurePolicyDrift(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            failure_kind="blank_input",
            reason="analysis_failure_kind_unknown",
        ),
        "provider_event='analysis_failure_policy_drift'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; failure_kind='blank_input'; "
        "error.reason='analysis_failure_kind_unknown'",
    ),
    (
        events.AnalysisFailureRecoveryPending(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            failure_kind="blank_input",
        ),
        "provider_event='analysis_failure_recovery_pending'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; failure_kind='blank_input'",
    ),
    (
        events.RunnerGenerationRetryStarted(
            provider_attempt_key="attempt-key", reason="response_unconfirmed",
        ),
        "provider_event='runner_generation_retry_started'; "
        "provider_attempt_key='attempt-key'; reason='response_unconfirmed'",
    ),
    (
        events.AnalysisRetryStarted(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            unavailability_kind="interpreter_unavailable",
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_started'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "unavailability_kind='interpreter_unavailable'; "
        "implementation_ref='e01'; analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisRetryKindChanged(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            previous_unavailability_kind="interpreter_unavailable",
            unavailability_kind="model_dependency_unavailable",
            retry_count=2,
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_kind_changed'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "previous_unavailability_kind='interpreter_unavailable'; "
        "unavailability_kind='model_dependency_unavailable'; retry_count=2; "
        "implementation_ref='e01'; analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisRetryStoppedByControl(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            unavailability_kind="interpreter_unavailable",
            retry_count=3,
            control_stage="retry_wait",
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_stopped_by_control'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "unavailability_kind='interpreter_unavailable'; retry_count=3; "
        "control_stage='retry_wait'; implementation_ref='e01'; "
        "analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisRetryBoundaryViolation(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            kind="interpreter_unavailable",
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_boundary_violation'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "outcome.kind='interpreter_unavailable'; implementation_ref='e01'; "
        "analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisOutcomeInvalid(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_outcome_invalid'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; implementation_ref='e01'; "
        "analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisImplementationActivationFailed(
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
            reason="activation_failed",
        ),
        "provider_event='analysis_implementation_activation_failed'; "
        "identity.implementation_ref='e01'; "
        "identity.analysis_kind_ref='mol_from_1h_peaks'; "
        "reason='activation_failed'",
    ),
    (
        events.ProcessFailed(),
        "provider_event='process_failed'",
    ),
    (
        events.StartupValidationFailed(stage="config", detail="invalid_document"),
        "provider_event='startup_validation_failed'; error.stage='config'; "
        "error.detail='invalid_document'",
    ),
    (
        events.ProviderEndpointNonSuccessResponse(http_status=429),
        "provider_event='provider_endpoint_non_success_response'; http_status=429",
    ),
    (
        events.InterpreterRoute(
            provider_attempt_key="attempt-key",
            disposition="succeeded",
            configuration_id=None,
            attempted_configuration_ids=("remote", "local"),
        ),
        "interpreter_event='route'; provider_attempt_key='attempt-key'; "
        "disposition='succeeded'; configuration_id=None; "
        "attempted_configuration_ids=('remote', 'local')",
    ),
    (
        events.ProgressConfirmed(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            phase=_Phase.PREPARING,
            condition_code=None,
            updated_at=_AT,
        ),
        "provider_event='progress_confirmed'; "
        "self.provider_attempt_key='attempt-key'; "
        "self.execution_attempt_ref='execution:one'; "
        "command.phase.value='preparing'; command.condition_code=None; "
        f"updated_at='{_AT_TEXT}'",
    ),
    (
        events.AttemptStarted(
            job_ref="job:one",
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            started_at=_AT,
        ),
        "provider_event='attempt_started'; feed.job_ref='job:one'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        f"started_at='{_AT_TEXT}'",
    ),
    (
        events.AttemptCompleted(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            analysis_result_ref="analysis-result:one",
            committed_at=_AT,
            replayed=False,
        ),
        "provider_event='attempt_completed'; provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        "receipt.analysis_result_ref='analysis-result:one'; "
        f"committed_at='{_AT_TEXT}'; receipt.replayed=False",
    ),
    (
        events.AttemptFailed(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            failure_code="blank_input",
            committed_at=_AT,
            replayed=True,
        ),
        "provider_event='attempt_failed'; provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        "command.failure_code='blank_input'; "
        f"committed_at='{_AT_TEXT}'; receipt.replayed=True",
    ),
    (
        events.FatalRun(reason="unexpected_job_feed_outcome"),
        "provider_event='fatal_run'; reason='unexpected_job_feed_outcome'",
    ),
    (events.StatusPublishFailed(detail="Fixture status error."), "provider_event='status_publish_failed'; detail='Fixture status error.'"),
    (events.ShutdownForced(), "provider_event='shutdown_forced'"),
    (
        events.ProviderOperationsFailed(),
        "provider_event='provider_operations_failed'",
    ),
    (
        events.AnalysisProcessorUnavailable(
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_processor_unavailable'; "
        "implementation.identity.implementation_ref='e01'; "
        "implementation.identity.analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AttemptObservationUnavailable(),
        "provider_event='attempt_observation_unavailable'",
    ),
    (
        events.AttemptObservationRecovered(),
        "provider_event='attempt_observation_recovered'",
    ),
    (
        events.AnalysisUnavailable(
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_unavailable'; "
        "self.identity.implementation_ref='e01'; "
        "self.identity.analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisRecovered(
            retry_count=4,
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_recovered'; self._analysis_retry_count=4; "
        "self.identity.implementation_ref='e01'; "
        "self.identity.analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.FeedCapacityReached(has_provider_execution_attempt=True),
        "provider_event='feed_capacity_reached'; "
        "has_provider_execution_attempt=True",
    ),
    (
        events.AttemptConflict(provider_attempt_key="attempt-key"),
        "provider_event='attempt_conflict'; provider_attempt_key='attempt-key'",
    ),
    (
        events.ReconciliationRequired(
            provider_attempt_key="attempt-key",
            reconciliation_stage="complete",
            reconciliation_evidence="required",
            execution_attempt_ref="execution:one",
            terminal_command_sha256="sha256:" + "a" * 64,
            reconciliation_reason="delivery_commit_possible",
            protocol_failure_reason=_Phase.PROTOCOL,
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='reconciliation_required'; "
        "outcome.provider_attempt_key='attempt-key'; "
        "reconciliation_stage='complete'; reconciliation_evidence='required'; "
        "outcome.execution_attempt_ref='execution:one'; "
        f"outcome.terminal_command_sha256='sha256:{'a' * 64}'; "
        "reconciliation_reason='delivery_commit_possible'; "
        "protocol_failure_reason.value='unexpected_response'; "
        "identity.implementation_ref='e01'; "
        "identity.analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.JobCancelled(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
        ),
        "provider_event='job_cancelled'; "
        "outcome.provider_attempt_key='attempt-key'; "
        "outcome.execution_attempt_ref='execution:one'",
    ),
    (
        events.AttemptExpired(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
        ),
        "provider_event='attempt_expired'; "
        "outcome.provider_attempt_key='attempt-key'; "
        "outcome.execution_attempt_ref='execution:one'",
    ),
    (
        events.AttemptActiveReplaySkipped(
            job_ref="job:one",
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            started_at=_AT,
        ),
        "provider_event='attempt_active_replay_skipped'; "
        "selection.input.job_ref='job:one'; "
        "provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        f"started_at='{_AT_TEXT}'",
    ),
    (
        events.AttemptTerminalSkipped(
            job_ref="job:one",
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            state="succeeded", replayed=True,
            started_at=_AT,
        ),
        "provider_event='attempt_terminal_skipped'; "
        "selection.input.job_ref='job:one'; "
        "provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        "receipt.state='succeeded'; receipt.replayed=True; "
        f"started_at='{_AT_TEXT}'",
    ),
    (
        events.ProviderAttemptStartFailed(
            implementation_ref="e01", job_ref="job:one", provider_attempt_key="attempt-key",
            campaign_may_have_committed=True, detail="safe evidence",
        ),
        "provider_event='provider_attempt_start_failed'; implementation_ref='e01'; "
        "job_ref='job:one'; provider_attempt_key='attempt-key'; "
        "campaign_may_have_committed=True; detail='safe evidence'",
    ),
    (events.ServerAUnavailable(), "provider_event='server_a_unavailable'"),
    (events.JobFeedUnavailable(), "provider_event='job_feed_unavailable'"),
    (events.JobFeedRecovered(implementation_ref="e01"), "provider_event='job_feed_recovered'; implementation_ref='e01'"),
    (
        events.JobFeedInvalid(reason="page_shape"),
        "provider_event='job_feed_invalid'; error.reason='page_shape'",
    ),
    (
        events.ProviderIntakeReadFailed(
            operation="job_input", implementation_ref="e01", detail="safe evidence",
        ),
        "provider_event='provider_intake_read_failed'; operation='job_input'; "
        "implementation_ref='e01'; detail='safe evidence'",
    ),
    (
        events.UnexpectedInternalException(detail="safe evidence"),
        "provider_event='unexpected_internal_exception'; detail='safe evidence'",
    ),
    (
        events.AnalysisRetryRecovered(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            unavailability_kind="interpreter_unavailable",
            retry_count=2,
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_recovered'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "unavailability_kind='interpreter_unavailable'; retry_count=2; "
        "implementation_ref='e01'; analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.AnalysisRetryCancelled(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            unavailability_kind="interpreter_unavailable",
            retry_count=2,
            control_stage="task_cancelled",
            implementation_ref="e01",
            analysis_kind_ref="mol_from_1h_peaks",
        ),
        "provider_event='analysis_retry_cancelled'; "
        "request.provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; "
        "unavailability_kind='interpreter_unavailable'; retry_count=2; "
        "control_stage='task_cancelled'; implementation_ref='e01'; "
        "analysis_kind_ref='mol_from_1h_peaks'",
    ),
    (
        events.ProviderHelloFailed(detail="Retirement unconfirmed."),
        "provider_event='provider_hello_failed'; detail='Retirement unconfirmed.'",
    ),
    (
        events.ProviderHelloUnavailable(detail="API unavailable."),
        "provider_event='provider_hello_unavailable'; detail='API unavailable.'",
    ),
    (
        events.ProviderHelloRejected(
            analysis_kind_refs=("mol_from_1h_peaks", "peaks_from_mol"),
            retry_interval_seconds="60.0",
            description="The complete announcement will be retried.",
            detail="HTTP 404 resource_not_found.",
        ),
        "provider_event='provider_hello_rejected'; "
        "analysis_kind_refs=('mol_from_1h_peaks', 'peaks_from_mol'); "
        "retry_interval_seconds='60.0'; "
        "description='The complete announcement will be retried.'; "
        "detail='HTTP 404 resource_not_found.'",
    ),
    (
        events.ProviderHelloPublished(accepted_at=_AT),
        f"provider_event='provider_hello_published'; accepted_at='{_AT_TEXT}'",
    ),
    (
        events.RunnerChildRetirementConfirmed(
            runner_role="e_01_jvae_nmrexp",
            operation="0123456789abcdef0123456789abcdef",
            returncode=-9,
            scratch_released=True,
        ),
        "provider_event='runner_child_retirement_confirmed'; "
        "runner_role='e_01_jvae_nmrexp'; "
        "operation='0123456789abcdef0123456789abcdef'; "
        "returncode=-9; scratch_released=True",
    ),
    (
        events.StartupValidated(
            product_id="default",
            config_schema_id="magnet.provider.process.v1_2",
        ),
        "provider_event='startup_validated'; product_id='default'; "
        "config_schema_id='magnet.provider.process.v1_2'",
    ),
)


class ProviderEventCatalogueTests(unittest.TestCase):
    def test_exhaustive_operator_message_golden(self) -> None:
        self.assertCountEqual(
            [type(event) for event, _message in _EVENT_CASES],
            events.PROVIDER_EVENT_TYPES,
        )
        for event, expected in _EVENT_CASES:
            with self.subTest(event=type(event).__name__):
                self.assertEqual(events.render_provider_event(event), expected)
                self.assertLessEqual(
                    len(expected.encode("utf-8")),
                    events.MAX_PROVIDER_EVENT_BYTES,
                )
                prefix = f"{event.EVENT_FIELD}={event.EVENT_CODE!r}"
                self.assertTrue(expected.startswith(prefix))

    def test_catalogue_identity_and_constructor_posture_are_closed(self) -> None:
        identities = {
            (event_type.EVENT_FIELD, event_type.EVENT_CODE)
            for event_type in events.PROVIDER_EVENT_TYPES
        }
        self.assertEqual(len(identities), len(events.PROVIDER_EVENT_TYPES))
        self.assertEqual(
            [
                event_type
                for event_type in events.PROVIDER_EVENT_TYPES
                if event_type.EVENT_FIELD == "interpreter_event"
            ],
            [events.InterpreterEndpointFailed, events.InterpreterRoute],
        )
        for event, _expected in _EVENT_CASES:
            event_type = type(event)
            self.assertFalse(hasattr(event, "__dict__"))
            self.assertNotIn("__post_init__", event_type.__dict__)
            self.assertTrue(event_type.__dataclass_params__.frozen)
            parameters = inspect.signature(event_type).parameters.values()
            self.assertTrue(
                all(
                    parameter.kind is inspect.Parameter.KEYWORD_ONLY
                    for parameter in parameters
                )
            )
            if fields(event):
                first = fields(event)[0]
                with self.assertRaises(FrozenInstanceError):
                    setattr(event, first.name, getattr(event, first.name))

    def test_event_admission_is_exact_and_the_hierarchy_is_sealed(self) -> None:
        event = events.StatusPublishFailed(detail="Fixture status error.")
        self.assertIs(events.require_provider_event(event), event)
        with self.assertRaises(events.ProviderEventError) as raised:
            events.ProviderEvent()
        self.assertEqual(raised.exception.reason, "event_type")
        with self.assertRaises(TypeError):
            class ForeignEvent(events.ProviderEvent):
                EVENT_CODE = "foreign"

    def test_optional_omission_is_distinct_from_observed_none(self) -> None:
        endpoint = events.InterpreterEndpointFailed(
            configuration_id="local",
            failure_kind="timeout",
            failure_reason="aggregate_timeout",
            failure_state=None,
        )
        route = events.InterpreterRoute(
            provider_attempt_key="attempt-key",
            disposition="unavailable",
            configuration_id=None,
            attempted_configuration_ids=("local",),
        )
        self.assertNotIn("failure_state", events.render_provider_event(endpoint))
        self.assertIn("configuration_id=None", events.render_provider_event(route))

    def test_scalar_validation_rejects_without_rendering_foreign_object(self) -> None:
        class Foreign:
            repr_called = False
            str_called = False

            def __repr__(self) -> str:
                self.repr_called = True
                return "private"

            def __str__(self) -> str:
                self.str_called = True
                return "private"

        foreign = Foreign()
        with self.assertRaises(events.ProviderEventError) as raised:
            events.AttemptConflict(provider_attempt_key=foreign)  # type: ignore[arg-type]
        self.assertEqual(raised.exception.reason, "fact_value")
        self.assertFalse(foreign.repr_called)
        self.assertFalse(foreign.str_called)

    def test_scalar_values_must_match_the_declared_field_schema(self) -> None:
        cases = (
            lambda: events.AttemptConflict(provider_attempt_key=1),
            lambda: events.FeedCapacityReached(has_provider_execution_attempt=1),
            lambda: events.AnalysisRecovered(
                retry_count=True,
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
            lambda: events.InterpreterRoute(
                provider_attempt_key="attempt-key",
                disposition="succeeded",
                configuration_id=None,
                attempted_configuration_ids=["local"],
            ),
            lambda: events.ProgressConfirmed(
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                phase=_NumericEnum.VALUE,
                condition_code=None,
                updated_at=_AT,
            ),
            lambda: events.AttemptStarted(
                job_ref="job:one",
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                started_at=_DatetimeSubclass(2026, 8, 3, tzinfo=UTC),
            ),
        )
        for construct in cases:
            with self.subTest(construct=construct):
                with self.assertRaises(events.ProviderEventError) as raised:
                    construct()
                self.assertEqual(raised.exception.reason, "fact_value")

    def test_text_facts_are_strict_utf8_and_bounded(self) -> None:
        maximum = "é" * (events._MAX_EVENT_FACT_TEXT_BYTES // 2)
        event = events.AttemptConflict(provider_attempt_key=maximum)
        self.assertIn(repr(maximum), events.render_provider_event(event))

        for value, reason in (
            (maximum + "x", "fact_text_too_large"),
            ("\ud800", "fact_value"),
            (_StringSubclass("value"), "fact_value"),
        ):
            with self.subTest(reason=reason, value_type=type(value)):
                with self.assertRaises(events.ProviderEventError) as raised:
                    events.AttemptConflict(provider_attempt_key=value)
                self.assertEqual(raised.exception.reason, reason)

        newline = events.JobFeedInvalid(reason="first\nsecond")
        rendered = events.render_provider_event(newline)
        self.assertEqual(len(rendered.splitlines()), 1)
        self.assertIn("error.reason='first\\nsecond'", rendered)

    def test_integer_facts_use_the_signed_64_bit_boundary(self) -> None:
        for value in (
            events._MIN_EVENT_FACT_INTEGER,
            events._MAX_EVENT_FACT_INTEGER,
        ):
            event = events.ProviderEndpointNonSuccessResponse(http_status=value)
            self.assertIn(f"http_status={value}", events.render_provider_event(event))
        for value in (
            events._MIN_EVENT_FACT_INTEGER - 1,
            events._MAX_EVENT_FACT_INTEGER + 1,
        ):
            with self.assertRaises(events.ProviderEventError) as raised:
                events.ProviderEndpointNonSuccessResponse(http_status=value)
            self.assertEqual(raised.exception.reason, "fact_integer_out_of_range")
        with self.assertRaises(events.ProviderEventError) as raised:
            events.ProviderEndpointNonSuccessResponse(http_status=True)
        self.assertEqual(raised.exception.reason, "fact_value")

    def test_enum_facts_share_the_bounded_text_contract(self) -> None:
        event = events.ProgressConfirmed(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            phase=_Phase.PREPARING,
            condition_code=None,
            updated_at=_AT,
        )
        self.assertIn("command.phase.value='preparing'", events.render_provider_event(event))

        oversized_enum = Enum(
            "OversizedEnum",
            {"VALUE": "x" * (events._MAX_EVENT_FACT_TEXT_BYTES + 1)},
        )
        for phase, reason in (
            (_NumericEnum.VALUE, "fact_value"),
            (oversized_enum.VALUE, "fact_text_too_large"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaises(events.ProviderEventError) as raised:
                    events.ProgressConfirmed(
                        provider_attempt_key="attempt-key",
                        execution_attempt_ref="execution:one",
                        phase=phase,
                        condition_code=None,
                        updated_at=_AT,
                    )
                self.assertEqual(raised.exception.reason, reason)

    def test_string_tuple_facts_are_exact_and_bounded(self) -> None:
        maximum_items = tuple(
            "é" * 32 for _ in range(events._MAX_EVENT_FACT_TUPLE_ITEMS)
        )
        event = events.InterpreterRoute(
            provider_attempt_key="attempt-key",
            disposition="unavailable",
            configuration_id=None,
            attempted_configuration_ids=maximum_items,
        )
        self.assertIn(repr(maximum_items), events.render_provider_event(event))

        overflow_text = maximum_items[:-1] + (maximum_items[-1] + "x",)
        cases = (
            (maximum_items + ("extra",), "fact_tuple_too_large"),
            (overflow_text, "fact_tuple_too_large"),
            (["local"], "fact_value"),
            (_TupleSubclass(("local",)), "fact_value"),
            ((_StringSubclass("local"),), "fact_value"),
        )
        for attempted, reason in cases:
            with self.subTest(reason=reason, value_type=type(attempted)):
                with self.assertRaises(events.ProviderEventError) as raised:
                    events.InterpreterRoute(
                        provider_attempt_key="attempt-key",
                        disposition="unavailable",
                        configuration_id=None,
                        attempted_configuration_ids=attempted,
                    )
                self.assertEqual(raised.exception.reason, reason)

    def test_complete_event_budget_is_enforced_during_construction(self) -> None:
        seed_values = ("x",) * 5
        seed = events.ProcessFailed(
            stage=seed_values[0],
            implementation_ref=seed_values[1],
            analysis_kind_ref=seed_values[2],
            preparation_stage=seed_values[3],
            detail=seed_values[4],
        )
        framing_bytes = (
            len(events.render_provider_event(seed).encode("utf-8"))
            - len(seed_values)
        )
        remaining = events.MAX_PROVIDER_EVENT_BYTES - framing_bytes
        lengths = []
        for _ in seed_values:
            length = min(events._MAX_EVENT_FACT_TEXT_BYTES, remaining)
            lengths.append(length)
            remaining -= length
        self.assertEqual(remaining, 0)
        values = tuple("x" * length for length in lengths)
        exact = events.ProcessFailed(
            stage=values[0],
            implementation_ref=values[1],
            analysis_kind_ref=values[2],
            preparation_stage=values[3],
            detail=values[4],
        )
        self.assertEqual(
            len(events.render_provider_event(exact).encode("utf-8")),
            events.MAX_PROVIDER_EVENT_BYTES,
        )

        oversized_values = (*values[:-1], values[-1] + "x")
        with self.assertRaises(events.ProviderEventError) as raised:
            events.ProcessFailed(
                stage=oversized_values[0],
                implementation_ref=oversized_values[1],
                analysis_kind_ref=oversized_values[2],
                preparation_stage=oversized_values[3],
                detail=oversized_values[4],
            )
        self.assertEqual(raised.exception.reason, "event_too_large")

    def test_compiled_contract_is_the_only_scalar_authority(self) -> None:
        required = events._compile_event_fact_contract(str)
        optional = events._compile_event_fact_contract(str | None)
        none_only = events._compile_event_fact_contract(type(None))
        self.assertIs(optional.kind, required.kind)
        self.assertFalse(required.optional)
        self.assertTrue(optional.optional)
        self.assertEqual(none_only.render(None), "None")
        for annotation in (str | int, str | int | None):
            with self.assertRaises(events.ProviderEventError) as raised:
                events._compile_event_fact_contract(annotation)
            self.assertEqual(raised.exception.reason, "fact_annotation")

        event = events.AttemptConflict(provider_attempt_key="attempt-key")
        self.assertEqual(
            tuple(item.name for item in fields(event)),
            ("provider_attempt_key",),
        )
        self.assertFalse(hasattr(event, "__dict__"))

    def test_progress_unconfirmed_owns_conditional_fact_presence(self) -> None:
        delivery, rendered = next(
            case
            for case in _EVENT_CASES
            if type(case[0]) is events.ProgressUnconfirmed
        )
        self.assertIs(type(delivery), events.ProgressUnconfirmed)
        retry = events.ProgressUnconfirmed(
            request_provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            retry_condition_code=None,
            reason="condition_delivery_exception",
            implementation_ref="e01",
            analysis_kind_ref="kind",
        )
        self.assertEqual(
            events.render_provider_event(delivery),
            rendered,
        )
        self.assertEqual(
            events.render_provider_event(retry),
            "provider_event='progress_unconfirmed'; "
            "request.provider_attempt_key='attempt-key'; "
            "execution_attempt_ref='execution:one'; condition_code=None; "
            "reason='condition_delivery_exception'; implementation_ref='e01'; "
            "analysis_kind_ref='kind'",
        )

    def test_complex_shapes_reject_partial_or_incoherent_facts(self) -> None:
        cases = (
            lambda: events.CleanupFailed(
                operation="close",
                implementation_ref="e01",
            ),
            lambda: events.ProcessFailed(stage="config"),
            lambda: events.FatalRun(),
            lambda: events.ReconciliationRequired(
                provider_attempt_key="attempt-key",
                reconciliation_stage="attempt_observation",
                reconciliation_evidence="required",
                execution_attempt_ref="execution:one",
                reconciliation_reason="execution_attempt_not_found",
            ),
            lambda: events.ReconciliationRequired(
                provider_attempt_key="attempt-key",
                reconciliation_stage="attempt_observation",
                reconciliation_evidence="required",
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
            lambda: events.ReconciliationRequired(
                provider_attempt_key="attempt-key",
                reconciliation_stage="complete",
                reconciliation_evidence="required",
                execution_attempt_ref="execution:one",
                terminal_command_sha256="sha256:" + "a" * 64,
                reconciliation_reason="execution_attempt_not_found",
                protocol_failure_reason=_Phase.PROTOCOL,
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
            lambda: events.ProgressUnconfirmed(
                reason="delivery_unavailable",
                delivery_condition_code=None,
            ),
            lambda: events.ProgressUnconfirmed(
                bound_provider_attempt_key="attempt-key",
                bound_execution_attempt_ref="execution:one",
                phase=_Phase.PREPARING,
                delivery_condition_code=None,
                retry_condition_code="attempt_not_found",
                reason="delivery_unavailable",
            ),
            lambda: events.ProgressUnconfirmed(
                request_provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                delivery_condition_code="attempt_not_found",
                retry_condition_code=None,
                reason="retry_unavailable",
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
        )
        for construct in cases:
            with self.subTest(construct=construct):
                with self.assertRaises(events.ProviderEventError):
                    construct()

    def test_reconciliation_event_rejects_removed_start_shapes(self) -> None:
        cases = (
            ("required", None),
            ("invalid_response", "invalid_response_json"),
            ("drifting_response", "job_ref_mismatch"),
        )
        for evidence, reason in cases:
            with self.subTest(evidence=evidence), self.assertRaises(
                events.ProviderEventError
            ) as raised:
                events.ReconciliationRequired(
                    provider_attempt_key="attempt-key",
                    reconciliation_stage="start",
                    reconciliation_evidence=evidence,
                    reconciliation_reason=reason,
                    implementation_ref="e01",
                    analysis_kind_ref="kind",
                )

            self.assertEqual(raised.exception.reason, "reconciliation_shape")

    def test_scalar_shape_failure_frame_retains_only_scalar_evidence(self) -> None:
        try:
            events.CleanupFailed(
                operation="close",
                implementation_ref="e01",
            )
        except events.ProviderEventError as error:
            traceback = error.__traceback__
        else:  # pragma: no cover - the assertion above is the contract
            self.fail("partial cleanup ownership was accepted")

        while (
            traceback is not None
            and traceback.tb_frame.f_code.co_name != "_validate_shape"
        ):
            traceback = traceback.tb_next
        self.assertIsNotNone(traceback)
        assert traceback is not None
        retained = tuple(traceback.tb_frame.f_locals.values())
        occurrence = next(
            value
            for value in retained
            if type(value) is events.CleanupFailed
        )
        self.assertIs(type(occurrence), events.CleanupFailed)
        for event_fact in fields(occurrence):
            events._compile_event_fact_contract(event_fact.type).render(
                getattr(occurrence, event_fact.name)
            )
        scalar_values = tuple(
            getattr(occurrence, event_fact.name)
            for event_fact in fields(occurrence)
        )
        for value in retained:
            if value is occurrence:
                continue
            observed = value if type(value) is tuple else (value,)
            self.assertTrue(all(item in scalar_values for item in observed))

    def test_representative_occurrences_retain_only_approved_scalars(self) -> None:
        representatives = (
            events.AttemptStarted(
                job_ref="job:one",
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                started_at=_AT,
            ),
            events.AttemptTerminalSkipped(
                job_ref="job:one",
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                state="succeeded", replayed=True,
                started_at=_AT,
            ),
            events.ProviderEndpointProblemDiagnostic(
                operation="execution_attempt_start",
                http_status=500,
                problem_code="problem",
                problem_detail="detail",
            ),
            events.AttemptCompleted(
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                analysis_result_ref="result:one",
                committed_at=_AT,
                replayed=False,
            ),
            events.ReconciliationRequired(
                provider_attempt_key="attempt-key",
                reconciliation_stage="attempt_observation",
                reconciliation_evidence="required",
                execution_attempt_ref="execution:one",
                reconciliation_reason="attempt_not_found",
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
        )
        for event in representatives:
            with self.subTest(event=type(event).__name__):
                self.assertNotIn("canonical_body", repr(event))
                self.assertNotIn("specification_text", repr(event))


if __name__ == "__main__":
    unittest.main()
