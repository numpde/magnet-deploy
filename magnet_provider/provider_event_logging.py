"""Own provider event disposition independently of event production."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Callable, Self


_LOGGER = logging.getLogger(__name__)


_EventLogger = Callable[[str], None]


def event_message(**facts: object) -> str:
    """Render producer-owned facts without making a second fact vocabulary.

    Keyword names keep the operator-facing label beside the observation that
    chose it, while allowing values to come directly from their real owners.
    ``repr`` preserves value types and keeps escaped text on one log line. This
    mechanical boundary deliberately does not validate, classify, or route an
    event; those responsibilities remain with the producer and the selected
    ``ProviderEventLogging`` destination.
    """

    return "; ".join(f"{name}={value!r}" for name, value in facts.items())


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderEventLogging:
    """Choose where each kind of provider event is logged.

    The code that observes an event still decides which facts are safe and
    useful to include. This object decides only whether that complete message
    goes to INFO, DEBUG, WARNING, or another destination.

    Each event has its own destination. Two events may use the same log level
    today without being forced to change together later. Related messages should
    share one loaded instance so one observation cannot straddle a policy change.
    ``load`` currently reads code-owned policy without performing I/O.
    """

    """Log that Server A answered with a non-success HTTP status.

    This is the basic operational record for the response. It contains the
    status and safe request-correlation facts, but it does not decide whether
    the request was rejected, unavailable, or left with an uncertain result.
    """
    server_a_non_success_response: _EventLogger = field(repr=False)

    """Log the optional problem code and explanation returned by Server A.

    This is separate from the basic non-success record so operators can lower
    or suppress descriptive API text without hiding the response itself. The
    provider's lifecycle decision comes from the response contract, not from
    this diagnostic wording.
    """
    server_a_problem_diagnostic: _EventLogger = field(repr=False)

    """Log how an interpretation attempt was routed.

    The message names the selected interpreter configuration, when there was
    one, and the resulting disposition. It never includes prompts, model
    responses, or scientific input and output.
    """
    interpreter_route: _EventLogger = field(repr=False)

    """Log why one interpreter endpoint could not complete its attempt.

    The message contains the validated endpoint identifier and a small set of
    provider-owned failure labels. It does not copy library exception text or
    model content into the operator log.
    """
    interpreter_endpoint_failure: _EventLogger = field(repr=False)

    """Log successful removal of an incomplete terminal-intent staging file.

    The staged bytes never became a command that the provider was authorized
    to deliver. This event therefore reports completed local cleanup, not the
    loss or retirement of an upstream terminal result.
    """
    incomplete_terminal_intent_discarded: _EventLogger = field(repr=False)

    """Log that Server A confirmed one complete progress snapshot.

    The message identifies the Attempt, phase, condition, and confirmation
    timestamp. Progress remains an observation and does not decide the
    Attempt's lifecycle outcome.
    """
    progress_confirmed: _EventLogger = field(repr=False)

    """Log that delivery of one progress observation was not confirmed.

    The message retains whether delivery may have committed. This destination
    must not turn reporting uncertainty into a scientific failure or trigger
    an automatic replay of the same snapshot.
    """
    progress_unconfirmed: _EventLogger = field(repr=False)

    """Log that Server A created one fresh execution Attempt.

    The message binds the selected Job and local provider-attempt key to the
    execution identity and start time returned by Server A. Replayed or already
    terminal starts are deliberately excluded because no new work was admitted.
    """
    attempt_started: _EventLogger = field(repr=False)

    """Log that Server A committed one successful analysis result.

    The message identifies the retained terminal command by its Attempt and
    returned result identities. It reports both original and replayed receipts;
    durable command ownership makes either receipt the same completed outcome.
    """
    attempt_completed: _EventLogger = field(repr=False)

    """Log that Server A committed one policy-authorized analysis failure.

    The message includes the bounded public failure code but not the scientific
    failure explanation. The exact terminal command remains in durable storage
    until the receipt has been accepted and the local intent can be retired.
    """
    attempt_failed: _EventLogger = field(repr=False)

    """Log a terminal-intent storage failure that stops safe delivery.

    The message contains only the store's closed operation and reason labels.
    Delivery cannot continue because the provider can no longer prove durable
    ownership or retirement of the exact terminal command.
    """
    terminal_intent_store_failed: _EventLogger = field(repr=False)

    """Log a retryable terminal-intent store outage during startup recovery.

    The message contains only the store's closed operation and reason labels.
    It describes an outage from which startup recovery may still recover.
    """
    terminal_intent_store_unavailable: _EventLogger = field(repr=False)

    """Log that startup recovery can read its terminal-intent store again.

    This closes one or more previously reported store-outage phases. It does
    not imply that a retained terminal command existed or was delivered.
    """
    terminal_intent_store_recovered: _EventLogger = field(repr=False)

    """Log that startup recovery found a durable terminal command.

    The message identifies the retained Attempt command. Delivery may still
    require retries or reconciliation, so this reports recovered ownership
    rather than successful upstream completion.
    """
    terminal_intent_recovered: _EventLogger = field(repr=False)

    """Log that startup recovery retired a durable terminal command.

    This event follows an authoritative receipt or cancellation outcome and
    means the local replay obligation no longer remains in the store.
    """
    terminal_intent_retired: _EventLogger = field(repr=False)

    """Log one process-owned cleanup operation that did not finish cleanly.

    The cleanup campaign continues through later owners despite this warning.
    The message contains only closed operation, resource, and implementation
    facts; private exception text remains outside the operator log.
    """
    cleanup_failed: _EventLogger = field(repr=False)

    """Log the closed reason that makes a provider lane stop fatally.

    The message is the last safe diagnosis before the lane publishes fatal
    status. Private exception text is excluded from this operator boundary.
    """
    fatal_run: _EventLogger = field(repr=False)

    """Log that the process could not publish a truthful status transition.

    A retry could overwrite the last truthful state with one never reached, so
    the process stops instead of treating status publication as best effort.
    """
    status_publish_failed: _EventLogger = field(repr=False)

    """Log that graceful shutdown reached its configured drain deadline.

    The process has begun forced closure of effect-capable owners and will join
    the operation before exiting. The message contains no child exception text.
    """
    shutdown_forced: _EventLogger = field(repr=False)

    """Log that the provider's owned operation group did not finish normally.

    This covers both an operation exception and task cancellation. The original
    failure still crosses the process boundary; its private text is not logged.
    """
    provider_operations_failed: _EventLogger = field(repr=False)

    """Log one contiguous runner-readiness outage.

    The message identifies the selected implementation and required runner.
    Repeated false probes in the same recovery campaign do not repeat it.
    """
    runner_unavailable: _EventLogger = field(repr=False)

    """Log loss of authoritative Attempt observation for one selected Job.

    This is the process-side lane-health transition. It emits once until a
    later authoritative observation restores availability; the controller's
    ``attempt_observation_failed`` event separately reports the closed cause.
    """
    attempt_observation_unavailable: _EventLogger = field(repr=False)

    """Log restoration of authoritative Attempt observation.

    This closes the process-side outage reported by
    ``attempt_observation_unavailable``. It does not replace the controller's
    causal failure evidence.
    """
    attempt_observation_recovered: _EventLogger = field(repr=False)

    """Log that the selected analysis implementation became unavailable.

    This health transition is distinct from the controller's analysis-retry
    lifecycle events. It describes whether the lane can currently analyze,
    independent of why one particular retry attempt started or changed kind.
    """
    analysis_unavailable: _EventLogger = field(repr=False)

    """Log that the selected analysis implementation became usable again.

    This closes the lane-health outage and reports its retry count. Controller
    retry events separately describe the lifecycle of the selected Attempt.
    """
    analysis_recovered: _EventLogger = field(repr=False)

    """Log a retryable failure to retain a terminal command.

    No durable replay command exists yet. If retry cannot continue, the
    provider must reconcile rather than claim a successor can replay delivery.
    """
    terminal_retention_unavailable: _EventLogger = field(repr=False)

    """Log a retryable failure to retire a delivered terminal command.

    Server A has resolved delivery, but the provider has not cleared its local
    durable command. Retrying prevents stale replay state from being abandoned.
    """
    terminal_retirement_unavailable: _EventLogger = field(repr=False)

    """Log a retryable failure to deliver a retained terminal command.

    The exact command is durable and replayable, while its upstream delivery
    remains unresolved. A successor may safely resume this same obligation.
    """
    terminal_delivery_unavailable: _EventLogger = field(repr=False)

    """Log that a complete feed traversal reached its configured page budget.

    No Job beyond the observed pages is admitted. The message records whether
    the traversal was prioritizing Jobs with an existing provider Attempt.
    """
    feed_capacity_reached: _EventLogger = field(repr=False)

    """Log that Server A already has an in-progress Attempt for the Job.

    The provider holds this analysis lane instead of starting duplicate work.
    The message contains the authoritative Attempt identity and start time.
    """
    attempt_in_progress: _EventLogger = field(repr=False)

    """Log that Attempt start conflicted with the selected provider key.

    The conflict leaves no authorized local execution path, so the provider
    holds the lane with the safe provider-attempt identity returned upstream.
    """
    attempt_conflict: _EventLogger = field(repr=False)

    """Log closed evidence that requires operator reconciliation.

    The message identifies the affected implementation and the bounded stage,
    reason, and command evidence retained after private inputs were released.
    """
    reconciliation_required: _EventLogger = field(repr=False)

    """Log that cancellation ended one started execution Attempt.

    The message identifies the provider attempt and Server A execution Attempt.
    Cancellation has already been authoritatively observed and analysis has
    been joined before this process-side lifecycle record is emitted.
    """
    job_cancelled: _EventLogger = field(repr=False)

    """Log that Attempt start returned an already-terminal Attempt.

    No analysis runs locally. The message binds the selected Job to Server A's
    terminal Attempt identity, disposition, and original start time.
    """
    attempt_terminal_replayed: _EventLogger = field(repr=False)

    """Log that selected-Job API work could not complete with Server A.

    The lane withdraws feed availability and paces before a new traversal. This
    event reports the selected-Job outage rather than a feed-page response.
    """
    server_a_unavailable: _EventLogger = field(repr=False)

    """Log that one feed traversal could not complete with Server A.

    The lane withdraws feed availability and paces before starting a fresh
    traversal. Repeated unavailable traversals remain separate observations.
    """
    job_feed_unavailable: _EventLogger = field(repr=False)

    """Log that a feed document violated the local feed contract.

    The message retains only the feed parser's closed failure reason. The
    invalid document and any remote text remain outside the operator log.
    """
    job_feed_invalid: _EventLogger = field(repr=False)

    """Log an unexpected exception at the admission-loop boundary.

    The event is deliberately content-free because arbitrary exception text or
    tracebacks may retain scientific input, remote content, or credentials.
    """
    unexpected_internal_exception: _EventLogger = field(repr=False)

    """Log why Attempt observation could no longer authorize local work.

    The message contains only the closed observation reason and Attempt
    identities. The resulting reconciliation hold is a separate lifecycle
    decision; this destination reports the cause rather than that effect.
    """
    attempt_observation_failed: _EventLogger = field(repr=False)

    """Log that processor unavailability escaped its required retry boundary.

    This is an internal contract violation: unavailable analysis must be paced
    inside the retry loop and cannot become a normal analysis outcome. The
    message identifies the implementation and closed unavailability kind.
    """
    analysis_retry_boundary_violation: _EventLogger = field(repr=False)

    """Log disagreement between a classified failure and reviewed policy.

    The message includes only the closed failure kind and policy reason. The
    provider holds the Attempt because the classification and loaded policy
    could not form an authorized upstream failure command.
    """
    analysis_failure_policy_drift: _EventLogger = field(repr=False)

    """Log a classified analysis failure that policy deliberately holds.

    A held failure is neither discarded nor sent to Server A. The message names
    the started Attempt and bounded failure kind so an operator can distinguish
    deliberate review policy from delivery or processor failure.
    """
    analysis_failure_held: _EventLogger = field(repr=False)

    """Log the first unavailable outcome that starts analysis retry.

    Local unready state has been published and a best-effort upstream condition
    report has been attempted when this event is emitted. The message identifies
    the implementation, Attempt, and kind entering the paced retry loop.
    """
    analysis_retry_started: _EventLogger = field(repr=False)

    """Log that the unavailable reason changed during one retry loop.

    The message retains both closed kinds and the completed retry count. This is
    a change in the observed outage, not a new Attempt or a second retry owner.
    """
    analysis_retry_kind_changed: _EventLogger = field(repr=False)

    """Log successful recovery from an analysis-unavailability retry.

    Local ready state has been published and the upstream condition clear was
    attempted before this event. The recovered result then continues through
    the existing success, failure, or reconciliation handling.
    """
    analysis_retry_recovered: _EventLogger = field(repr=False)

    """Log that process control stopped analysis retry without a result.

    The message names the control stage that declined publication or pacing.
    The started Attempt remains for reconciliation because control failure must
    not be projected as a scientific terminal outcome.
    """
    analysis_retry_stopped_by_control: _EventLogger = field(repr=False)

    """Log cancellation of an active analysis retry task.

    Cancellation is expected lifecycle control, so it has a destination
    independent of warning-level retry stops. It deliberately issues no
    condition clear; the message identifies task_cancelled as its stage.
    """
    analysis_retry_cancelled: _EventLogger = field(repr=False)

    """Log a processor result outside the closed analysis outcome vocabulary.

    The provider records only Attempt identities, never the unexpected object's
    representation. The invalid carrier becomes a reconciliation failure rather
    than being interpreted as a scientific result.
    """
    analysis_outcome_invalid: _EventLogger = field(repr=False)

    """Log that one periodic provider hello could not be confirmed.

    Hello is human-facing presentation rather than admission authority. A missed
    publication is therefore recorded for operators and retried on the normal
    publication cadence without stopping analysis lanes.
    """
    provider_hello_unavailable: _EventLogger = field(repr=False)

    """Log Server A's acceptance of one current provider hello.

    The message contains only the accepted timestamp returned for the prepared
    product presentation. Each later publication is a new observation and may
    use a newly loaded logging policy.
    """
    provider_hello_published: _EventLogger = field(repr=False)

    """Log that a prepared implementation could not activate its runtime.

    The closed reason distinguishes failure before a runtime owner existed from
    failure after the owner was published for cleanup. The message contains only
    static implementation identities; the private exception propagates without
    being rendered here.
    """
    analysis_implementation_activation_failed: _EventLogger = field(repr=False)

    """Log successful offline validation of the selected provider product.

    The message identifies the product and process-document contract that were
    validated. It is emitted only after shared policy, credentials, hello text,
    and every implementation binding have passed without opening live clients.
    """
    startup_validated: _EventLogger = field(repr=False)

    """Log the safe terminal diagnosis for a failed provider run command.

    Specific startup boundaries may add their closed stage and implementation
    evidence. Unexpected exceptions intentionally collapse to the event name so
    private runtime details do not enter the operator log.
    """
    process_failed: _EventLogger = field(repr=False)

    """Log the safe terminal diagnosis for failed offline startup validation.

    The evidence rules match runtime startup, but this destination remains
    separate so operators can distinguish a rejected preflight command from a
    provider process that failed while starting or serving.
    """
    startup_validation_failed: _EventLogger = field(repr=False)

    @classmethod
    def load(cls) -> Self:
        return cls(
            server_a_non_success_response=cls._info,
            server_a_problem_diagnostic=cls._debug,
            interpreter_route=cls._info,
            interpreter_endpoint_failure=cls._warning,
            incomplete_terminal_intent_discarded=cls._warning,
            progress_confirmed=cls._info,
            progress_unconfirmed=cls._warning,
            attempt_started=cls._info,
            attempt_completed=cls._info,
            attempt_failed=cls._info,
            terminal_intent_store_failed=cls._warning,
            terminal_intent_store_unavailable=cls._info,
            terminal_intent_store_recovered=cls._info,
            terminal_intent_recovered=cls._info,
            terminal_intent_retired=cls._info,
            cleanup_failed=cls._warning,
            fatal_run=cls._info,
            status_publish_failed=cls._info,
            shutdown_forced=cls._info,
            provider_operations_failed=cls._info,
            runner_unavailable=cls._info,
            attempt_observation_unavailable=cls._info,
            attempt_observation_recovered=cls._info,
            analysis_unavailable=cls._info,
            analysis_recovered=cls._info,
            terminal_retention_unavailable=cls._info,
            terminal_retirement_unavailable=cls._info,
            terminal_delivery_unavailable=cls._info,
            feed_capacity_reached=cls._info,
            attempt_in_progress=cls._info,
            attempt_conflict=cls._info,
            reconciliation_required=cls._info,
            job_cancelled=cls._info,
            attempt_terminal_replayed=cls._info,
            server_a_unavailable=cls._info,
            job_feed_unavailable=cls._info,
            job_feed_invalid=cls._info,
            unexpected_internal_exception=cls._info,
            attempt_observation_failed=cls._warning,
            analysis_retry_boundary_violation=cls._error,
            analysis_failure_policy_drift=cls._warning,
            analysis_failure_held=cls._warning,
            analysis_retry_started=cls._warning,
            analysis_retry_kind_changed=cls._warning,
            analysis_retry_recovered=cls._info,
            analysis_retry_stopped_by_control=cls._warning,
            analysis_retry_cancelled=cls._info,
            analysis_outcome_invalid=cls._error,
            provider_hello_unavailable=cls._info,
            provider_hello_published=cls._info,
            analysis_implementation_activation_failed=cls._error,
            startup_validated=cls._info,
            process_failed=cls._error,
            startup_validation_failed=cls._error,
        )

    @staticmethod
    def _info(message: str) -> None:
        _LOGGER.info("%s", message)

    @staticmethod
    def _debug(message: str) -> None:
        _LOGGER.debug("%s", message)

    @staticmethod
    def _warning(message: str) -> None:
        _LOGGER.warning("%s", message)

    @staticmethod
    def _error(message: str) -> None:
        _LOGGER.error("%s", message)
