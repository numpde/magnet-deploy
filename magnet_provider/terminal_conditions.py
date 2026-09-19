"""One disposable observation; the exact terminal obligation remains authoritative."""
from magnet_provider._nmr_api_failures import attempt_is_closed, terminal_report_condition
from magnet_provider.attempt_progress import prepare_attempt_progress, parse_attempt_progress_response
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import TerminalReportRetained


async def publish_terminal_condition(client, key, command, automation):
    store = client.terminal_outbox
    phase = store.reporting_phase(command.execution_attempt_ref)
    facts = store.inspection_facts(key)
    evidence = facts["api_evidence"]
    if ((facts["observed_state"] is not None and attempt_is_closed(facts["observed_state"]))
            or (evidence is not None and evidence["verified"] and evidence["status"] == 404)):
        return
    if phase is None:
        ProviderEventLogging.load().emit(TerminalReportRetained(description=
            store.describe(key) + " No user reporting condition was sent: retained phase is unknown."))
        return
    observation = prepare_attempt_progress(execution_attempt_ref=command.execution_attempt_ref,
        phase=phase, condition_code=terminal_report_condition(automation))
    try:
        raw = await client.client.report_attempt_progress(observation)
        parse_attempt_progress_response(raw, command=observation)
    except Exception:
        ProviderEventLogging.load().emit(TerminalReportRetained(description=
            store.describe(key) + " Reporting-condition delivery is unconfirmed; terminal recovery is unchanged."))
    else:
        ProviderEventLogging.load().emit(TerminalReportRetained(description=
            store.describe(key) + " API accepted the reporting observation; this does not confirm terminal delivery."))
