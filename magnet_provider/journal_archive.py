"""Archive one investigated held obligation after a fresh authenticated read."""
import argparse
import asyncio
import json
from pathlib import Path
import time

from ._nmr_api_failures import attempt_is_closed
from .attempt_read import parse_attempt_read_response
from .inspection_document import validate_archive_document, validate_archive_failure_document
from .provider_http import ProviderHttpClient
from .provider_protocol import ExecutionAttemptReadUnavailable, ExecutionAttemptNotFound, ProviderProtocolFailure
from .provider_process import (_load_startup_inputs, _load_server_tls_trust,
    _prepare_provider_http_profile, _open_server_http_client)
from .terminal_outbox import TerminalOutbox, validate_archive_reason


def _read_failure(outcome):
    if isinstance(outcome, ExecutionAttemptReadUnavailable):
        condition = 'Attempt read unavailable; restore API access before retrying'
    elif isinstance(outcome, ExecutionAttemptNotFound):
        condition = 'Attempt is not visible to this provider; investigate API access and the retained identity'
    elif isinstance(outcome, ProviderProtocolFailure):
        condition = 'Attempt read rejected: ' + outcome.reason.value
    else:
        condition = 'Attempt read returned an unsupported response'
    problem = getattr(outcome, 'problem', None)
    if problem is not None:
        condition += ('; verified API cause' if problem.verified else '; unverified response evidence')
        for label, value in (('code', problem.code), ('request_id', problem.header_request_id),
                ('body_request_id', problem.body_request_id), ('detail', problem.detail)):
            if value is not None:
                condition += '; ' + label + '=' + value
        if problem.verified and problem.recovery_description:
            condition += '; ' + problem.recovery_description
    return ValueError(condition + '. Retained report and prior uncertainty are preserved; no automatic resend.')


async def archive_closed(store, api, key, attempt_ref, digest, reason):
    validate_archive_reason(reason)
    command, job_ref, _ = store.archive_selection(key, attempt_ref, digest)
    raw = await api.read_execution_attempt(command.execution_attempt_ref)
    if type(raw) is not bytes:
        raise _read_failure(raw)
    snapshot = parse_attempt_read_response(raw,
        expected_execution_attempt_ref=attempt_ref, expected_job_ref=job_ref)
    if not attempt_is_closed(snapshot.attempt_state):
        raise ValueError('Attempt remains in progress; retained report and prior uncertainty are preserved; no automatic resend')
    result = store.archive_closed(key, digest, raw, reason)
    return validate_archive_document({**result, 'schema_id': 'magnet.journal_archive.v1',
        'command_retained': True, 'delivery': 'unconfirmed', 'api_mutation': 'none',
        'current_automation': 'stopped', 'next_actor': 'provider_operator',
        'next_action': 'Inspect retained archive evidence, then restart the owning deployment to resume eligible work. This archived command will not be resent; local archival sends no update to the end user.'})


async def _run(product, args):
    validate_archive_reason(args.reason)
    configured, credential = _load_startup_inputs(product,
        Path('/run/config/magnet-provider/provider.toml'), maximum_shutdown_drain_seconds=args.maximum_shutdown_drain_seconds)
    trust = _load_server_tls_trust(configured.shared)
    profile = _prepare_provider_http_profile(configured.shared, credential)
    directory = Path('/var/lib/magnet-provider/terminal')
    # Archival cannot create an empty recovery journal when selection is wrong.
    if not (directory / 'terminal.sqlite3').is_file():
        raise ValueError('Existing retained outbox is required')
    store = TerminalOutbox(directory,
        binding=configured.shared.server_a_origin + '|' + credential.identity.provider_ref)
    try:
        async with _open_server_http_client(trust) as transport:
            api = ProviderHttpClient(http_client=transport, profile=profile, clock=lambda: int(time.time()))
            try:
                return await archive_closed(store, api, args.provider_attempt_key,
                    args.execution_attempt_ref, args.record_digest, args.reason)
            finally:
                await api.join_response_cleanup()
    finally:
        store.close()


def main(product, arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('provider-attempt-key', 'execution-attempt-ref', 'record-digest', 'reason'):
        parser.add_argument('--' + field, required=True)
    parser.add_argument('--maximum-shutdown-drain-seconds', required=True, type=float)
    args = parser.parse_args(arguments)
    try:
        print(json.dumps(asyncio.run(_run(product, args)), sort_keys=True))
    except (RuntimeError, OSError, ValueError, TypeError) as error:
        detail = ' '.join(str(error).split()).encode('utf-8')[:2048].decode('utf-8', errors='ignore')
        failure = validate_archive_failure_document({'schema_id': 'magnet.journal_archive_failure.v1',
            'error': detail or 'Journal archival could not be confirmed.', 'archive_state': 'unconfirmed',
            'next_actor': 'provider_operator',
            'next_action': 'Preserve the outbox; inspect before retrying the same selection or restarting. No API mutation was requested.'})
        print(json.dumps(failure, sort_keys=True))
        return 2
    return 0
