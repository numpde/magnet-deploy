"""Admit selected Jobs and compose the shared SDK's live Attempt owners.

Magnet owns pre-START input/readiness and feed disposition. The SDK owns START,
phase observation, execution admission, exact terminal handoff and settlement.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from enum import StrEnum

from provider_core.api import ApiFailure, ProviderAPI
from provider_core.attempt_record import AcknowledgedAttempt, RecoveryScope, StartPending
from provider_core.attempt_request import start_body
from provider_core.controller import (
    ActiveStartReplayHeld, AttemptController, ControllerFailed, LiveStartPolicy, StartDeferred,
)
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.execution import (
    AttemptExecutor, ConditionRecovery, ExecutionFailed, ExecutionStopped,
    ObservationGapExpired, ObservationRecovery,
)
from provider_core.job_feed import DiscoveredJob
from provider_core.ownership import AttemptClaims, LiveCapacityFull
from provider_core.producer_checkpoint import DeliveryAcceptedCheckpoint, checkpoint_acknowledgement
from provider_core.task_boundary import contain_task_exit

from magnet_provider.analysis_contract import AnalysisOutcomeUnresolved
from magnet_provider.analysis_lane import RunningAnalysisLane
from magnet_provider.analysis_lane_control import SelectedJobControl
from magnet_provider.interpreter import InterpretingSession, InterpreterRetirementError
from magnet_provider.analysis_processor_readiness import wait_for_processor_ready
from magnet_provider.attempt_identity import provider_attempt_key
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.diagnostic_text import core_failure_diagnostic, exception_diagnostic
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as events
from magnet_provider.provider_pacing import ProviderPace, call_provider_pace
from magnet_provider.provider_status import AnalysisLaneStatusBoard, ProviderHoldStatus
from magnet_provider.run_generation import run_generation_admits, run_generation_fingerprint
from magnet_provider.run_outcome import FatalRunError


class SelectedJobDisposition(StrEnum):
    CONTINUE_CURRENT_TRAVERSAL = "continue_current_traversal"
    CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING = "continue_current_traversal_with_feed_recovery_pending"
    EXIT_SUCCESS = "exit_success"
    EXIT_FAILURE = "exit_failure"


def lane_scope(lane: RunningAnalysisLane, api_origin: str) -> RecoveryScope:
    generation = lane.authority.generation
    return RecoveryScope(api_origin, generation.provider_ref, lane.identity.implementation_ref,
                         run_generation_fingerprint(generation))


async def run_selected_job(
    selection: DiscoveredJob, *, lane: RunningAnalysisLane, intake_api: ProviderAPI,
    new_attempt_api: Callable[[], ProviderAPI], new_delivery_client: Callable[[], SharedDeliveryClient],
    claims: AttemptClaims, retain_controller: Callable[[AttemptController], None],
    status_board: AnalysisLaneStatusBoard, forced_shutdown: asyncio.Event, pace: ProviderPace,
) -> SelectedJobDisposition:
    """Retain the selected job until its controller and status work have finished."""
    observer = asyncio.current_task()
    initial_cancellations = 0 if observer is None else observer.cancelling()
    task = asyncio.create_task(contain_task_exit(_run_selected_job,
        selection, lane=lane, intake_api=intake_api, new_attempt_api=new_attempt_api,
        new_delivery_client=new_delivery_client, claims=claims, retain_controller=retain_controller,
        status_board=status_board, forced_shutdown=forced_shutdown, pace=pace,
    ))
    cancellation = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as error:
            if task.done() and task.cancelled():
                try:
                    task.result()
                except asyncio.CancelledError as child:
                    observer_cancellation = cancellation
                    if (observer_cancellation is None and observer is not None
                            and observer.cancelling() > initial_cancellations):
                        observer_cancellation = error
                        status_board.stop_event.set()
                    if observer_cancellation is not None:
                        raise BaseExceptionGroup(
                            "The selected job and its observer were both cancelled.",
                            (observer_cancellation, child),
                        ) from None
                    raise
            if cancellation is None:
                cancellation = error
                status_board.stop_event.set()
        except (Exception, BaseExceptionGroup) as error:
            if cancellation is not None:
                raise BaseExceptionGroup(
                    "The selected job failed and its observer was cancelled.",
                    (cancellation, error),
                ) from None
            raise
    if cancellation is not None:
        raise cancellation
    return result


async def _run_selected_job(
    selection: DiscoveredJob, *, lane: RunningAnalysisLane, intake_api: ProviderAPI,
    new_attempt_api: Callable[[], ProviderAPI], new_delivery_client: Callable[[], SharedDeliveryClient],
    claims: AttemptClaims, retain_controller: Callable[[AttemptController], None],
    status_board: AnalysisLaneStatusBoard, forced_shutdown: asyncio.Event, pace: ProviderPace,
) -> SelectedJobDisposition:
    """Keep preflight reversible, then retain the one actual SDK controller."""
    generation = lane.authority.generation
    if (selection.analysis_kind_ref != generation.analysis_kind_ref
            or not run_generation_admits(generation, created_at=selection.created_at)):
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    scope = lane_scope(lane, intake_api.origin)
    if claims.owns_job(scope, selection.input.job_ref):
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    key = provider_attempt_key(
        provider_ref=generation.provider_ref, run_generation_fingerprint=scope.generation_id,
        job_ref=selection.input.job_ref, input_fingerprint=selection.input.input_fingerprint,
    )
    policy, identity = lane.configured.policy, lane.identity
    logging = ProviderEventLogging.load()
    control = SelectedJobControl(identity=identity, event_logging=logging,
                                 status_board=status_board, policy=policy, pace=pace)
    while not status_board.stop_event.is_set():
        try:
            instructions = await intake_api.job_input(
                selection.input, analysis_kind_ref=generation.analysis_kind_ref, owner=intake_api,
            )
        except ApiFailure as failure:
            await intake_api.retire(owner=intake_api)
            logging.emit(events.ProviderIntakeReadFailed(
                operation="job_input", implementation_ref=identity.implementation_ref,
                detail=core_failure_diagnostic(failure),
            ))
            if failure.status == 404 and failure.problem_code == "resource_not_found":
                return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
            if not intake_api.can_retry_read(failure):
                raise FatalRunError("provider_input_read_failed") from failure
            status_board.set_feed_available(identity.implementation_ref, False)
            if await call_provider_pace(pace, status_board.stop_event,
                                       policy.operational_poll_interval_seconds,
                                       minimum_delay_seconds=failure.retry_after_seconds or None):
                return SelectedJobDisposition.EXIT_SUCCESS
            return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING
        ready = await lane.processor.ensure_ready()
        if type(ready) is not bool:
            raise FatalRunError("analysis_processor_readiness_result")
        if ready:
            break
        del instructions
        if not await wait_for_processor_ready(lane, event_logging=logging, starts_unavailable=True,
                                             status_board=status_board, pace=pace):
            return SelectedJobDisposition.EXIT_SUCCESS
    else:
        return SelectedJobDisposition.EXIT_SUCCESS
    if status_board.stop_event.is_set():
        return SelectedJobDisposition.EXIT_SUCCESS

    def start_retry(pending, failure, seconds):
        logging.emit(events.ProviderAttemptStartFailed(
            implementation_ref=identity.implementation_ref, job_ref=pending.input.job_ref,
            provider_attempt_key=key, campaign_may_have_committed=failure.attempt_mutation_may_have_committed,
            detail=core_failure_diagnostic(failure),
        ))

    def start_recovered(acknowledged, failure):
        logging.emit(events.AttemptStarted(
            job_ref=acknowledged.start.input.job_ref, provider_attempt_key=key,
            execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
            started_at=acknowledged.admission.started_at,
        ))

    def observation_retry(acknowledged, failure, seconds):
        status_board.set_attempt_observation_available(identity.implementation_ref, False)
        logging.emit(events.AttemptObservationReadFailed(
            provider_attempt_key=key, execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
            detail=core_failure_diagnostic(failure),
        ))

    def observation_recovered(acknowledged, failure):
        status_board.set_attempt_observation_available(identity.implementation_ref, True)
        logging.emit(events.AttemptObservationRecovered(
            provider_attempt_key=key, execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
        ))

    def progress_unconfirmed(acknowledged, phase, failure):
        logging.emit(events.ProgressUnconfirmed(
            bound_provider_attempt_key=key,
            bound_execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
            phase=AttemptProgressPhase(phase), reason="api_failure", detail=core_failure_diagnostic(failure),
        ))

    def condition_retry(acknowledged, phase, condition, failure, seconds):
        logging.emit(events.ProgressUnconfirmed(
            bound_provider_attempt_key=key,
            bound_execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
            phase=AttemptProgressPhase(phase), delivery_condition_code=condition,
            reason="api_failure", detail=core_failure_diagnostic(failure),
        ))

    def condition_recovered(acknowledged, phase, condition, failure):
        return None

    def delivery_retry(acknowledged, failure, seconds):
        status_board.set_terminal_redelivery(identity.implementation_ref, True)
        logging.emit(events.TerminalHandoffRetry(
            provider_attempt_key=key, execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
            retry_interval_seconds=str(seconds), detail=core_failure_diagnostic(failure),
        ))

    session = lane.processor.create_session(
        authority=lane.authority, report_availability=control.report_analysis_availability,
        wait_before_retry=control.wait_before_analysis_retry,
    )
    interpreter_held = False

    async def observe_original_interpreter_retirement(acknowledged, retirement):
        nonlocal interpreter_held
        if (status_board.stop_event.is_set() or control.operation_control_error is not None
                or type(retirement) is not InterpreterRetirementError
                or not isinstance(session, InterpretingSession)):
            return False
        executor = controller.operation
        if (type(executor) is not AttemptExecutor or executor.session is not session
                or acknowledged is not executor._acknowledged):
            raise RuntimeError("Cannot wait for interpreter retirement: the original Attempt executor is absent.")
        claim = executor.claim
        controller.require_execution_ready(claim, executor, acknowledged)
        claim.require_start(pending)
        claim.require(pending.scope, acknowledged.admission.execution_attempt_ref)
        if not interpreter_held:
            status_board.set_hold(
                implementation_ref=identity.implementation_ref,
                status=ProviderHoldStatus.INTERPRETER_RETIREMENT,
            )
            interpreter_held = True
            logging.emit(events.AnalysisAttemptHeld(
                provider_attempt_key=key,
                execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
                failure_kind="interpreter_retirement_unconfirmed",
                detail=(
                    f"Implementation {identity.implementation_ref} retains its original Attempt "
                    "while the supervised interpreter child has not retired. "
                    "Other analysis lanes remain independently available."
                ),
            ))

        # The SDK owns its child and the original exit observer. This waiter
        # observes only its public retirement fact; it creates no new HTTP
        # exchange, replacement child, deadline or scientific computation.
        while not retirement.owner.retirement_confirmed:
            if status_board.stop_event.is_set():
                return False
            try:
                await asyncio.wait_for(status_board.stop_event.wait(), timeout=0.1)
            except TimeoutError:
                pass
        if status_board.stop_event.is_set():
            return False
        await retirement.settle()
        controller.require_execution_ready(claim, executor, acknowledged)
        return True
    api, delivery = new_attempt_api(), new_delivery_client()
    controller = AttemptController.live(
        api, claims, session, scope=scope, stopping=forced_shutdown,
        admission_stopping=status_board.stop_event,
        start_policy=LiveStartPolicy(cadence_seconds=policy.operational_poll_interval_seconds,
                                     on_retry=start_retry, on_recovered=start_recovered),
        preverified_input=instructions, allow_active_start_replay=False,
        delivery=delivery, on_delivery_retry=delivery_retry,
        delivery_retry_initial_seconds=1, delivery_retry_max_seconds=30,
        allowed_job_states=frozenset({"open", "closed"}),
        poll_seconds=policy.operational_poll_interval_seconds, task_settle_seconds=10,
        observation_recovery=ObservationRecovery(
            gap_seconds=policy.maximum_cancellation_observation_gap_seconds,
            backoff_max_seconds=policy.operational_poll_interval_seconds,
            on_retry=observation_retry,
            on_recovered=observation_recovered,
        ),
        on_unconfirmed_phase_progress=progress_unconfirmed,
        condition_recovery=ConditionRecovery(
            window_seconds=policy.maximum_cancellation_observation_gap_seconds,
            backoff_max_seconds=policy.operational_poll_interval_seconds,
            on_retry=condition_retry,
            on_recovered=condition_recovered,
        ),
    )
    if isinstance(session, InterpretingSession):
        session.observe_interpreter_retirement = observe_original_interpreter_retirement
    retain_controller(controller)
    pending = StartPending(scope, generation.analysis_kind_ref, selection.input,
                           start_body(selection.input.job_ref, key))
    result = None
    failure = None
    settled_revocation = None
    cancellation = None
    try:
        result = await controller.run(pending)
    except asyncio.CancelledError as error:
        cancellation = error
        raise
    except ControllerFailed as error:
        failure = error
        try:
            settled_revocation = await controller.settle_revocation(error)
        except asyncio.CancelledError as interruption:
            cancellation = interruption
            raise
    finally:
        if isinstance(session, InterpretingSession):
            session.observe_interpreter_retirement = None
        held_unresolved = (
            failure is not None
            and isinstance(failure.cause, ExecutionFailed)
            and isinstance(failure.cause.cause, (AnalysisOutcomeUnresolved, ObservationGapExpired))
        )
        try:
            if not (held_unresolved and controller.shutdown_ready):
                await controller.settle()
        except ControllerFailed as error:
            if held_unresolved or not controller.work_settled:
                if cancellation is not None:
                    independent = [cause for cause in error.cleanup_failures if cause is not cancellation]
                    if control.operation_control_error is not None:
                        independent.insert(0, control.operation_control_error)
                    _report_interpreter_diagnostic(session, logging)
                    if independent:
                        raise cancellation from BaseExceptionGroup(
                            "Caller cancellation retained independent control or cleanup failures.", independent,
                        )
                    raise cancellation
                _report_interpreter_diagnostic(session, logging)
                _raise_control_failure(control, error)
                raise
            if failure is None and result is None:
                failure = error
        if cancellation is not None:
            _report_interpreter_diagnostic(session, logging)
            if control.operation_control_error is not None:
                raise cancellation from control.operation_control_error

    if interpreter_held and controller.shutdown_ready:
        status_board.clear_interpreter_hold(identity.implementation_ref)
    _report_interpreter_diagnostic(session, logging)
    _raise_control_failure(control, failure)
    if settled_revocation is not None:
        event = events.JobCancelled if settled_revocation.job_state == "cancelled" else events.AttemptExpired
        logging.emit(event(provider_attempt_key=key, execution_attempt_ref=settled_revocation.execution_attempt_ref))
    elif failure is not None:
        cause = failure.cause
        if isinstance(cause, LiveCapacityFull):
            if await call_provider_pace(pace, status_board.stop_event, policy.operational_poll_interval_seconds):
                return SelectedJobDisposition.EXIT_SUCCESS
            return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
        if isinstance(cause, ExecutionFailed):
            if isinstance(cause.cause, ExecutionStopped):
                observed = cause.cause.observation
                if observed.job_state != "cancelled" and observed.state != "expired":
                    raise FatalRunError("attempt_state_contradiction") from failure
                if cause.outcome is None:
                    raise failure
                executor = controller.operation
                if not isinstance(executor, AttemptExecutor):
                    raise FatalRunError("attempt_suppression_owner") from failure
                await executor.retain_suppressed_disposition()
                try:
                    await controller.settle()
                except ControllerFailed:
                    if not controller.shutdown_ready:
                        raise
                event = events.JobCancelled if observed.job_state == "cancelled" else events.AttemptExpired
                logging.emit(event(provider_attempt_key=key, execution_attempt_ref=observed.execution_attempt_ref))
            elif isinstance(cause.cause, (AnalysisOutcomeUnresolved, ObservationGapExpired)):
                controller.require_held_failure(pending, failure)
                logging.emit(events.AnalysisAttemptHeld(
                    provider_attempt_key=key, execution_attempt_ref=cause.attempt.admission.execution_attempt_ref,
                    failure_kind="analysis_outcome_unresolved" if isinstance(cause.cause, AnalysisOutcomeUnresolved)
                    else "observation_gap_expired",
                    detail=(
                        ("Cannot confirm the analysis outcome; this Attempt remains held without repeating the calculation. "
                         if isinstance(cause.cause, AnalysisOutcomeUnresolved)
                         else "Cannot maintain Attempt observation; this Attempt remains held. ")
                        + core_failure_diagnostic(failure)
                    ),
                ))
                return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
            else:
                raise failure
        else:
            raise failure
    elif isinstance(result, ActiveStartReplayHeld):
        receipt = result.acknowledgement.admission
        logging.emit(events.AttemptActiveReplaySkipped(
            job_ref=selection.input.job_ref, provider_attempt_key=key,
            execution_attempt_ref=receipt.execution_attempt_ref, started_at=receipt.started_at,
        ))
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    elif isinstance(result, StartDeferred):
        if result.failure is not None:
            logging.emit(events.ProviderAttemptStartFailed(
                implementation_ref=identity.implementation_ref, job_ref=selection.input.job_ref,
                provider_attempt_key=key, campaign_may_have_committed=result.may_have_committed,
                detail=core_failure_diagnostic(result.failure),
            ))
            refused = result.failure
            stale_or_limited = (
                refused.status == 404 and refused.problem_code == "resource_not_found"
            ) or (
                refused.status == 409 and refused.problem_code in {
                    "job_provider_attempt_limit_reached", "job_attempt_limit_reached",
                }
            )
            if refused.status == 409 and refused.problem_code == "provider_attempt_key_conflict":
                raise FatalRunError("provider_attempt_key_conflict") from refused
            if not stale_or_limited and not api.can_replay_start(refused):
                raise FatalRunError("provider_start_failed") from refused
            if stale_or_limited and not result.may_have_committed:
                return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
            if not result.may_have_committed:
                status_board.set_feed_available(identity.implementation_ref, False)
                if await call_provider_pace(pace, status_board.stop_event,
                                           policy.operational_poll_interval_seconds,
                                           minimum_delay_seconds=refused.retry_after_seconds or None):
                    return SelectedJobDisposition.EXIT_SUCCESS
                return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    elif isinstance(result, AcknowledgedAttempt):
        receipt = result.admission
        logging.emit(events.AttemptTerminalSkipped(
            job_ref=selection.input.job_ref, provider_attempt_key=key,
            execution_attempt_ref=receipt.execution_attempt_ref, state=receipt.state,
            replayed=receipt.replayed, started_at=receipt.started_at,
        ))
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    elif isinstance(result, DeliveryAcceptedCheckpoint):
        acknowledgement = checkpoint_acknowledgement(result)
        logging.emit(events.TerminalHandoffAccepted(
            provider_attempt_key=key, execution_attempt_ref=acknowledgement.admission.execution_attempt_ref,
            terminal_command_sha256=result.selection.body_sha256, operation=result.selection.operation.value,
        ))
        status_board.set_terminal_redelivery(identity.implementation_ref, False)
    else:
        raise FatalRunError("unexpected_run_outcome")
    status_board.revalidate_processor_after_terminal(identity.implementation_ref)
    if not await wait_for_processor_ready(lane, event_logging=logging, starts_unavailable=False,
                                         status_board=status_board, pace=pace):
        return SelectedJobDisposition.EXIT_SUCCESS
    return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL


def _raise_control_failure(control, lifecycle_failure):
    failure = control.operation_control_error
    if failure is None:
        return
    if lifecycle_failure is not None:
        raise ExceptionGroup(
            "Provider control publication and Attempt lifecycle failed independently.",
            (failure, lifecycle_failure),
        )
    raise failure


def _report_interpreter_diagnostic(session, logging):
    diagnostic = getattr(session, "interpreter_diagnostic_failure", None)
    interruption = getattr(session, "interpreter_interruption_failure", None)
    failures = [item for item in (diagnostic, interruption) if item is not None]
    if not failures:
        return
    failure = failures[0] if len(failures) == 1 else BaseExceptionGroup(
        "Interpreter retained independent diagnostic and interruption failures.", failures,
    )
    try:
        logging.emit(events.UnexpectedInternalException(detail=exception_diagnostic(failure, include_messages=False)))
    except Exception:
        # A second failed diagnostic sink cannot change an Attempt disposition.
        # The original exception remains on its session while that owner lives.
        return
