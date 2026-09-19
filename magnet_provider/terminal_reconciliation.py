"""Read-only reconciliation for the API's declared terminal conflict action."""
from collections.abc import Awaitable, Callable
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import TerminalReportRetained

from magnet_provider.attempt_read import parse_attempt_read_response, AttemptReadError
from magnet_provider.terminal_outbox import DurableTerminalClient, TerminalOutboxError
from magnet_provider.terminal_delivery import TerminalCommand
from magnet_provider.terminal_conditions import publish_terminal_condition


async def reconcile_terminal_command(
    command: TerminalCommand, *, provider_attempt_key: str,
    provider_client: DurableTerminalClient,
    wait_before_read: Callable[[], Awaitable[bool]],
):
    outbox = provider_client.terminal_outbox
    state, job_ref = outbox.recovery_context(provider_attempt_key)
    if state != "reconciling":
        return
    if job_ref is None:
        outbox.hold(provider_attempt_key, stop_read_recovery=True)
        await publish_terminal_condition(provider_client, provider_attempt_key, command, "held")
        raise TerminalOutboxError("Retained conflict has no Job binding for safe state reconciliation; exact report remains held")
    while True:
        outcome = await provider_client.read_execution_attempt(command.execution_attempt_ref)
        if type(outcome) is bytes:
            try:
                parse_attempt_read_response(outcome, expected_execution_attempt_ref=command.execution_attempt_ref,
                                            expected_job_ref=job_ref)
            except AttemptReadError:
                pass
            else:
                snapshot = outbox.observe_snapshot(provider_attempt_key, command, outcome)
                await publish_terminal_condition(provider_client, provider_attempt_key, command, "held")
                return snapshot
        ProviderEventLogging.load().emit(TerminalReportRetained(description=
            outbox.describe(provider_attempt_key) + " Current API state could not be verified; only the state read will retry."))
        retry = await wait_before_read()
        if type(retry) is not bool:
            raise TerminalOutboxError("Terminal read recovery pacing returned an invalid decision")
        if not retry:
            return
        await publish_terminal_condition(provider_client, provider_attempt_key, command, "reconciling")
