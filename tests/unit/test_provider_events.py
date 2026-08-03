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


_EVENT_CASES = (
    (
        events.ProviderEndpointProblemDiagnostic(
            http_status=503,
            problem_code="upstream_unavailable",
            problem_detail="line one\nline two",
        ),
        "provider_event='provider_endpoint_problem_diagnostic'; http_status=503; "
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
        events.TerminalIntentIncompletePendingDiscarded(),
        "provider_event='terminal_intent_incomplete_pending_discarded'",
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
        events.TerminalIntentStoreFailed(operation="load", reason="corrupt"),
        "provider_event='terminal_intent_store_failed'; "
        "error.operation='load'; error.reason='corrupt'",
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
        events.AnalysisFailureHeld(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            failure_kind="blank_input",
        ),
        "provider_event='analysis_failure_held'; "
        "provider_attempt_key='attempt-key'; "
        "execution_attempt_ref='execution:one'; failure_kind='blank_input'",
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
        events.TerminalIntentStoreUnavailable(operation="load", reason="busy"),
        "provider_event='terminal_intent_store_unavailable'; "
        "error.operation='load'; error.reason='busy'",
    ),
    (
        events.TerminalIntentStoreRecovered(),
        "provider_event='terminal_intent_store_recovered'",
    ),
    (
        events.TerminalIntentRecovered(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
        ),
        "provider_event='terminal_intent_recovered'; "
        "intent.provider_attempt_key='attempt-key'; "
        "intent.command.execution_attempt_ref='execution:one'",
    ),
    (
        events.TerminalIntentRetired(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
        ),
        "provider_event='terminal_intent_retired'; "
        "intent.provider_attempt_key='attempt-key'; "
        "intent.command.execution_attempt_ref='execution:one'",
    ),
    (
        events.FatalRun(reason="unexpected_job_feed_outcome"),
        "provider_event='fatal_run'; reason='unexpected_job_feed_outcome'",
    ),
    (events.StatusPublishFailed(), "provider_event='status_publish_failed'"),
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
        events.TerminalRetentionUnavailable(operation="retain", reason="busy"),
        "provider_event='terminal_retention_unavailable'; "
        "store_unavailability.operation='retain'; "
        "store_unavailability.reason='busy'",
    ),
    (
        events.TerminalRetirementUnavailable(operation="clear", reason="busy"),
        "provider_event='terminal_retirement_unavailable'; "
        "store_unavailability.operation='clear'; "
        "store_unavailability.reason='busy'",
    ),
    (
        events.TerminalDeliveryUnavailable(),
        "provider_event='terminal_delivery_unavailable'",
    ),
    (
        events.FeedCapacityReached(has_provider_execution_attempt=True),
        "provider_event='feed_capacity_reached'; "
        "has_provider_execution_attempt=True",
    ),
    (
        events.AttemptInProgress(
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            started_at=_AT,
        ),
        "provider_event='attempt_in_progress'; "
        "receipt.provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        f"started_at='{_AT_TEXT}'",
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
        events.AttemptTerminalReplayed(
            job_ref="job:one",
            provider_attempt_key="attempt-key",
            execution_attempt_ref="execution:one",
            disposition=_Phase.REPLAYED,
            started_at=_AT,
        ),
        "provider_event='attempt_terminal_replayed'; "
        "selection.input_facts.job_ref='job:one'; "
        "receipt.provider_attempt_key='attempt-key'; "
        "receipt.execution_attempt_ref='execution:one'; "
        "receipt.disposition.value='replayed_terminal'; "
        f"started_at='{_AT_TEXT}'",
    ),
    (events.ServerAUnavailable(), "provider_event='server_a_unavailable'"),
    (events.JobFeedUnavailable(), "provider_event='job_feed_unavailable'"),
    (
        events.JobFeedInvalid(reason="page_shape"),
        "provider_event='job_feed_invalid'; error.reason='page_shape'",
    ),
    (
        events.UnexpectedInternalException(),
        "provider_event='unexpected_internal_exception'",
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
        events.ProviderHelloUnavailable(),
        "provider_event='provider_hello_unavailable'",
    ),
    (
        events.ProviderHelloPublished(accepted_at=_AT),
        f"provider_event='provider_hello_published'; accepted_at='{_AT_TEXT}'",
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
        self.assertEqual(len(_EVENT_CASES), 54)
        self.assertEqual(
            tuple(type(event) for event, _message in _EVENT_CASES),
            events.PROVIDER_EVENT_TYPES,
        )
        for event, expected in _EVENT_CASES:
            with self.subTest(event=type(event).__name__):
                self.assertEqual(events.render_provider_event(event), expected)
                prefix = f"{event.EVENT_FIELD}={event.EVENT_CODE!r}"
                self.assertTrue(expected.startswith(prefix))

    def test_catalogue_identity_and_constructor_posture_are_closed(self) -> None:
        identities = {
            (event_type.EVENT_FIELD, event_type.EVENT_CODE)
            for event_type in events.PROVIDER_EVENT_TYPES
        }
        self.assertEqual(len(events.PROVIDER_EVENT_TYPES), 54)
        self.assertEqual(len(identities), 54)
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
            self.assertTrue(
                all(
                    events._is_event_fact_annotation(item.type)
                    for item in fields(event)
                )
            )

    def test_event_admission_is_exact_and_the_hierarchy_is_sealed(self) -> None:
        event = events.StatusPublishFailed()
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
                reconciliation_stage="analysis",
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
        retained = traceback.tb_frame.f_locals

        def is_scalar_evidence(value: object) -> bool:
            if type(value) in {str, int, bool, type(None), datetime}:
                return True
            if isinstance(value, Enum):
                return type(value.value) is str
            if type(value) is tuple:
                return all(is_scalar_evidence(item) for item in value)
            if type(value) in events.PROVIDER_EVENT_TYPES:
                return all(
                    is_scalar_evidence(getattr(value, item.name))
                    for item in fields(value)
                )
            return False

        self.assertTrue(
            all(is_scalar_evidence(value) for value in retained.values())
        )

    def test_representative_occurrences_retain_only_approved_scalars(self) -> None:
        representatives = (
            events.AttemptStarted(
                job_ref="job:one",
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                started_at=_AT,
            ),
            events.AttemptTerminalReplayed(
                job_ref="job:one",
                provider_attempt_key="attempt-key",
                execution_attempt_ref="execution:one",
                disposition=_Phase.REPLAYED,
                started_at=_AT,
            ),
            events.ProviderEndpointProblemDiagnostic(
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
                reconciliation_stage="start",
                reconciliation_evidence="required",
                implementation_ref="e01",
                analysis_kind_ref="kind",
            ),
        )
        permitted = (str, int, bool, type(None), _Phase, datetime, tuple)
        for event in representatives:
            with self.subTest(event=type(event).__name__):
                self.assertTrue(
                    all(
                        type(getattr(event, item.name)) in permitted
                        for item in fields(event)
                    )
                )
                self.assertNotIn("canonical_body", repr(event))
                self.assertNotIn("specification_text", repr(event))


if __name__ == "__main__":
    unittest.main()
