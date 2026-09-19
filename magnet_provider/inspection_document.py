"""Closed presentation contract for stopped terminal inspection; no recovery policy."""
import json
from datetime import datetime


def _fields(value, names):
    if type(value) is not dict or set(value) != set(names.split()):
        raise ValueError('Invalid terminal inspection fields')


def _text(value, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or not value or len(value.encode('utf-8')) > 16384 or any(ord(c) < 32 for c in value):
        raise ValueError('Invalid terminal inspection text')


def validate_inspection_document(document):
    _fields(document, 'schema_id recorded_owner current_automation inventory_scope next_actor next_action observed_at records')
    if document['schema_id'] != 'magnet.journal_inspection.v1' or document['current_automation'] != 'stopped':
        raise ValueError('Invalid terminal inspection envelope')
    if document['inventory_scope'] != 'retained_terminal_obligations' or document['next_actor'] != 'provider_operator':
        raise ValueError('Invalid inspection scope or current actor')
    _text(document['next_action'])
    _text(document['recorded_owner'])
    _text(document['observed_at'])
    if datetime.fromisoformat(document['observed_at']).utcoffset() is None:
        raise ValueError('Inspection requires an observation timezone')
    if type(document['records']) is not list or len(document['records']) > 64:
        raise ValueError('Invalid terminal inspection records')
    keys = set()
    for record in document['records']:
        _fields(record, 'provider_attempt_key execution_attempt_ref job_ref operation phase command_fingerprint record_digest command_byte_count command_retained delivery send_certainty observed_state api_evidence on_restart')
        for field in ('provider_attempt_key', 'execution_attempt_ref', 'command_fingerprint', 'record_digest'):
            _text(record[field])
        if record['provider_attempt_key'] in keys:
            raise ValueError('Duplicate inspection obligation')
        keys.add(record['provider_attempt_key'])
        _text(record['job_ref'], nullable=True)
        if record['operation'] not in ('complete', 'fail') or record['phase'] not in ('pending', 'held', 'reconciling'):
            raise ValueError('Invalid terminal inspection operation or phase')
        if type(record['command_byte_count']) is not int or record['command_byte_count'] <= 0 or record['command_retained'] is not True or record['delivery'] != 'unconfirmed':
            raise ValueError('Invalid retained command facts')
        if record['send_certainty'] not in ('may_have_committed', 'recorded_sends_did_not_commit'):
            raise ValueError('Invalid terminal inspection certainty')
        if record['observed_state'] not in (None, 'in_progress', 'succeeded', 'failed', 'expired'):
            raise ValueError('Invalid observed Attempt state')
        evidence = record['api_evidence']
        if evidence is not None:
            _fields(evidence, 'verified status problem_type title code detail request_id body_request_id current_send_effect recovery_mode rejection recovery_action recovery_description')
            if type(evidence['verified']) is not bool:
                raise ValueError('Invalid evidence authority')
            if type(evidence['status']) is not int or not 100 <= evidence['status'] <= 599:
                raise ValueError('Invalid evidence HTTP status')
            for name in set(evidence) - {'verified', 'status'}:
                _text(evidence[name], nullable=True)
            if not evidence['verified'] and any(evidence[name] is not None for name in ('recovery_action', 'recovery_description', 'recovery_mode', 'current_send_effect')):
                raise ValueError('Unverified evidence cannot declare recovery')
        restart = record['on_restart']
        _fields(restart, 'automatic_reads automatic_resends new_work next_actor next_action')
        for value in restart.values():
            _text(value)
    return document


def parse_inspection_document(raw, *, archive=False, failure=False):
    if type(raw) is not bytes or len(raw) > 4 * 1024 * 1024:
        raise ValueError('Invalid inspection output size')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate inspection field')
            result[key] = value
        return result
    try:
        return (validate_archive_failure_document if failure else validate_archive_document if archive else validate_inspection_document)(json.loads(raw.decode('utf-8'), object_pairs_hook=unique))
    except (UnicodeError, TypeError, RecursionError, json.JSONDecodeError) as error:
        raise ValueError('Invalid inspection output') from error


def validate_archive_document(document):
    _fields(document, 'schema_id archive_key record_digest execution_attempt_ref observed_state archive_database command_retained delivery api_mutation current_automation next_actor next_action')
    if (document['schema_id'] != 'magnet.journal_archive.v1'
            or document['command_retained'] is not True or document['delivery'] != 'unconfirmed'
            or document['api_mutation'] != 'none' or document['current_automation'] != 'stopped'
            or document['next_actor'] != 'provider_operator'):
        raise ValueError('Invalid archive facts')
    for field in ('archive_key', 'record_digest', 'execution_attempt_ref', 'archive_database', 'next_action', 'observed_state'):
        _text(document[field])
    return document


def validate_archive_failure_document(document):
    _fields(document, 'schema_id error archive_state next_actor next_action')
    if (document['schema_id'] != 'magnet.journal_archive_failure.v1'
            or document['archive_state'] != 'unconfirmed' or document['next_actor'] != 'provider_operator'):
        raise ValueError('Invalid archival failure facts')
    _text(document['error'])
    _text(document['next_action'])
    return document
