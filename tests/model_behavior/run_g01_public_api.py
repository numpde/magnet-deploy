"""Six opt-in public API Jobs; separate HTTP delivery from structure verification.

Ports submit/readback from nmrnet-repro54e9be7 api_prediction.py and the one-Job
witness recorded in note037. API-owned sign_request signs exact bytes; no request
is retried. Curated receipts preserve recovery identities, not response dumps.
The native phase parses reported molecules only; it never invokes a predictor.
"""
from __future__ import annotations

import argparse
import base64
from decimal import Decimal
from contextlib import redirect_stdout
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import signal
import ssl
import tempfile
import time
from urllib.parse import urlsplit
import uuid

FIXTURES = Path(__file__).with_name('fixtures')
CASE_IDS = (
    'ethanol__g01_unicode_solvent', 'methanol__g01_unicode_formula',
    'g01__exact_preservation', 'g01__ambiguous_formula',
    'g01__unsupported_temperature', 'ethanol__g01_undeuterated_solvent',
)
LOW_FIELDS = {'projected_atom_mapped_cxsmiles', 'h_atom_indices', 'h_shifts_ppm',
              'h_multiplicity', 'c_atom_indices', 'c_shifts_ppm'}


def load_cases():
    """Reuse the reviewed interpreter corpus as scientific intent, not live proof."""
    document = json.loads((FIXTURES / 'interpreter_cases.json').read_bytes())
    variants = {row['id']: row['variants']['g01'] for row in document['scenarios'] if row['id'] in CASE_IDS}
    cases = []
    for identifier in CASE_IDS:
        case = dict(variants[identifier], id=identifier)
        case['source'] = (FIXTURES / case['source_file']).read_text()
        cases.append(case)
    return cases


class Client:
    """One signed HTTPS exchange per call, using the API's installed signer."""
    def __init__(self, options, summary, retain):
        from nmr_api.discovery_examples.sign_request import main as sign_request
        self.sign = sign_request
        self.origin = urlsplit(options.origin)
        assert self.origin.scheme == 'https' and self.origin.hostname
        assert self.origin.username is None and self.origin.password is None
        assert self.origin.path in ('', '/') and not self.origin.query and not self.origin.fragment
        self.credential = Path(options.credential)
        metadata = self.credential.stat()
        assert metadata.st_uid == os.geteuid() and metadata.st_mode & 0o777 in (0o400, 0o600)
        self.summary, self.retain = summary, retain
        self.project, self.provider = options.project, options.provider

    def request(self, label, method, path, *, body=None, query='', status=200):
        headers = io.StringIO()
        dispatched = False
        port = self.origin.port if self.origin.port is not None else 443
        assert 1 <= port <= 65535, 'HTTPS origin requires a usable explicit or default port.'
        connection = http.client.HTTPSConnection(self.origin.hostname, port,
                                               timeout=30, context=ssl.create_default_context())
        try:
            with tempfile.TemporaryDirectory() as directory:
                arguments = [str(self.credential), method, self.origin.netloc, path, query]
                if body is not None:
                    file = Path(directory) / 'body.json'
                    file.write_bytes(body)
                    arguments.append(str(file))
                with redirect_stdout(headers):
                    self.sign(arguments)
            connection.connect()
            dispatched = True
            connection.request(method, path + ('?' + query if query else ''), body=body,
                               headers=dict(line.split(': ', 1) for line in headers.getvalue().splitlines()))
            response = connection.getresponse()
            content = response.read(1048577)
            self.summary['exchanges'].append({'operation': label, 'status': response.status})
            self.retain()
            assert len(content) <= 1048576, 'API witness response exceeds its evidence ceiling.'
            assert response.status == status, f'{label}: HTTP {response.status}; no mutation retry was sent.'
            return json.loads(content)
        except BaseException:
            if dispatched and method != 'GET':
                self.summary['mutation_reconciliation_required'] = label
                self.retain()
            raise
        finally:
            connection.close()


def json_bytes(document):
    return json.dumps(document, ensure_ascii=False, separators=(',', ':')).encode()


def submit_case(client, case, record, retain):
    """A Job stays closed until exact source and exclusive provider selection pass."""
    if record.get('job_ref') or record.get('creation_dispatched'):
        raise ValueError('This case already owns a dispatched operation; use readback, never create it again.')
    record['creation_dispatched'] = True
    retain()
    receipt = client.request('create-closed', 'POST', '/v1/jobs', status=201, body=json_bytes({
        'operation_ref': record['operation_ref'], 'project_ref': client.project,
        'analysis_kind_ref': 'peaks_from_mol', 'description': 'G01 API regression: ' + case['id'],
        'specification': case['source'], 'state': 'closed'}))
    assert receipt['replayed'] is False
    record['job_ref'] = receipt['job_ref']
    record['specification_fingerprint'] = receipt['specification_fingerprint']
    retain()
    path = '/v1/jobs/' + record['job_ref']
    selection = client.request('select-only-g01', 'PUT', path + '/providers',
                               body=json_bytes({'provider_refs': [client.provider]}))
    assert selection['provider_refs'] == [client.provider]
    readback = client.request('verify-exact-source', 'GET', path)
    assert readback['specification'] == case['source']
    assert receipt['specification_fingerprint'] == 'sha256:' + record['source_sha256']
    record['exact_source_readback'] = True
    retain()
    opened = client.request('open', 'PUT', path + '/state', body=b'{"state":"open"}')
    assert opened['job']['job_ref'] == record['job_ref'] and opened['job']['state'] == 'open'
    record['opened'] = True
    retain()


def verify_refusal(case, attempt, results, provider):
    assert not results, 'A scientific refusal must not leave an accepted prediction.'
    assert attempt['provider_ref'] == provider and attempt['state'] == 'failed'
    failure = attempt['provider_failure']
    assert failure['code'] == 'input_rejected', 'Operational failure is not a scientific input refusal.'
    message = failure['message']
    assert isinstance(message, str) and 0 < len(message) <= 4096
    assert any(term.casefold() in message.casefold() for term in case['expect']['message_must_mention_any']), 'Public refusal does not explain the scientific problem.'
    return {'code': failure['code'], 'message': message}


def verify_result(case, attempt, metadata, document, provider):
    assert attempt['state'] == 'succeeded' and attempt['provider_ref'] == provider
    assert metadata['provider_ref'] == provider
    assert metadata['execution_attempt_ref'] == attempt['execution_attempt_ref']
    for key, value in metadata.items():
        assert document[key] == value, 'Result identity differs from its listing.'
    raw = base64.b64decode(document['canonical_result_base64'], validate=True)
    assert len(raw) == document['result_byte_length']
    assert 'sha256:' + hashlib.sha256(raw).hexdigest() == document['result_fingerprint']
    result = json.loads(raw)
    expected = case['expected_interpretation']
    assert result['model_input'] == {'smiles': expected['smiles'], 'h_solvent': expected['solvent'], 'c_solvent': expected['solvent']}
    level = case.get('expected_verbosity', 'medium')
    assert result['verbosity'] == level
    assert any('conformer counts are not applied' in item for item in result['limitations'])
    if level == 'low':
        assert set(result['prediction']) == LOW_FIELDS
    prediction = result['prediction']
    for nucleus in ('h', 'c'):
        indices, shifts = prediction[nucleus + '_atom_indices'], prediction[nucleus + '_shifts_ppm']
        assert len(indices) == len(shifts), 'Prediction values do not cover the reported atoms.'
        assert all(type(value) is str and Decimal(value).is_finite() for value in shifts), 'Predicted shifts must be finite decimal text.'
    assert len(prediction['h_multiplicity']) == len(prediction['h_atom_indices'])
    return {'model_input': result['model_input'], 'verbosity': level,
            'limitations': result['limitations'], 'interpretation': result['interpretation'],
            'result_fingerprint': document['result_fingerprint'], 'result_byte_length': len(raw),
            'analysis_result_ref': metadata['analysis_result_ref'],
            'projected_atom_mapped_cxsmiles': result['prediction']['projected_atom_mapped_cxsmiles'],
            'h_atom_indices': result['prediction']['h_atom_indices'], 'c_atom_indices': result['prediction']['c_atom_indices']}


def observe_case(client, case, record, retain):
    path = '/v1/jobs/' + record['job_ref']
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        attempts = client.request('attempts', 'GET', path + '/execution-attempts', query='limit=100')
        assert attempts['job_ref'] == record['job_ref'] and attempts['next_cursor'] is None
        assert len(attempts['attempts']) <= 1, 'This case must have exactly one Attempt, without a retry.'
        if attempts['attempts'] and attempts['attempts'][0]['state'] in ('succeeded', 'failed', 'cancelled', 'expired'):
            attempt = attempts['attempts'][0]
            record['execution_attempt_ref'], record['attempt_state'] = attempt['execution_attempt_ref'], attempt['state']
            if 'provider_failure' in attempt:
                record['public_failure'] = attempt['provider_failure']
            retain()
            results = client.request('final-results', 'GET', path + '/analysis-results', query='limit=100')
            assert results['job_ref'] == record['job_ref'] and results['next_cursor'] is None
            if case['expect']['action'] == 'report_input_problem':
                record['public_failure'] = verify_refusal(case, attempt, results['results'], client.provider)
            else:
                assert len(results['results']) == 1, 'Expected one scientific result, not a refusal or operational failure.'
                metadata = results['results'][0]
                document = client.request('result', 'GET', path + '/analysis-results/' + metadata['analysis_result_ref'])
                assert document['job_ref'] == record['job_ref']
                record.update(verify_result(case, attempt, metadata, document, client.provider))
            record['api_passed'] = True
            retain()
            return
        time.sleep(3)
    raise TimeoutError('G01 API readback deadline; retain this Job and never repeat its mutation.')


def verify_structure(case, record):
    """Atom maps are correspondence; canonical isomeric identity is the oracle."""
    from rdkit import Chem
    parser = Chem.SmilesParserParams()
    parser.removeHs = False
    received = Chem.MolFromSmiles(record['projected_atom_mapped_cxsmiles'], parser)
    expected = Chem.MolFromSmiles(case['expected_interpretation']['smiles'], parser)
    assert received is not None and expected is not None
    expected = Chem.AddHs(expected)
    assert received.GetNumAtoms() == expected.GetNumAtoms(), 'Explicit-H result lost source population.'
    maps = {atom.GetAtomMapNum(): atom for atom in received.GetAtoms()}
    assert len(maps) == received.GetNumAtoms() and set(maps) == set(range(1, received.GetNumAtoms() + 1))
    for key, atomic_number in (('h_atom_indices', 1), ('c_atom_indices', 6)):
        eligible = sorted(number - 1 for number, atom in maps.items() if atom.GetAtomicNum() == atomic_number
                          and (atomic_number != 1 or atom.GetIsotope() in (0, 1)))
        assert all(type(index) is int for index in record[key])
        assert record[key] == eligible, 'Reported indices differ from the mapped eligible atoms.'
        expected_count = sum(atom.GetAtomicNum() == atomic_number and
                             (atomic_number != 1 or atom.GetIsotope() in (0, 1)) for atom in expected.GetAtoms())
        assert len(record[key]) == expected_count, 'Prediction population differs from the source molecule.'
    for atom in received.GetAtoms():
        atom.SetAtomMapNum(0)
    for atom in expected.GetAtoms():
        atom.SetAtomMapNum(0)
    assert Chem.MolToSmiles(Chem.AddHs(received), isomericSmiles=True) == Chem.MolToSmiles(Chem.AddHs(expected), isomericSmiles=True), 'Reported molecule changed isotope, charge, connectivity or stereochemistry.'
    record['reported_structure_verified'] = True


def retain_summary(path, summary):
    temporary = path.with_suffix('.pending')
    with temporary.open('w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(summary, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def deadline_reached(_signum, _frame):
    raise TimeoutError('G01 API suite deadline; retain original operation identities, no mutation retry.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-structures', action='store_true')
    parser.add_argument('--readback', action='store_true')
    parser.add_argument('--origin')
    parser.add_argument('--credential')
    parser.add_argument('--project')
    parser.add_argument('--provider')
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args(argv)
    os.umask(0o077)
    path = options.output / 'summary.json'
    cases = load_cases()
    if options.verify_structures or options.readback:
        summary = json.loads(path.read_bytes())
    else:
        with path.open('x'):
            pass
        summary = {'origin': options.origin, 'project_ref': options.project, 'provider_ref': options.provider,
                   'exchanges': [], 'passed': False, 'cases': [
                       {'id': case['id'], 'operation_ref': 'magnet-g01-api:' + uuid.uuid4().hex,
                        'source_sha256': hashlib.sha256(case['source'].encode()).hexdigest()} for case in cases]}
        retain_summary(path, summary)
    def retain():
        retain_summary(path, summary)
    if options.verify_structures:
        for case, record in zip(cases, summary['cases'], strict=True):
            assert record['id'] == case['id'] and record['api_passed']
            if case['expect']['action'] == 'submit_interpretation':
                verify_structure(case, record)
        summary['passed'] = True
        retain()
        print('PASS six G01 API cases, including reported molecular identity and public refusals.')
        return 0
    assert all((options.origin, options.credential, options.project, options.provider))
    assert (options.origin, options.project, options.provider) == (summary['origin'], summary['project_ref'], summary['provider_ref'])
    signal.signal(signal.SIGALRM, deadline_reached)
    signal.alarm(2220)
    client = Client(options, summary, retain)
    try:
        for case, record in zip(cases, summary['cases'], strict=True):
            assert record['id'] == case['id']
            if not options.readback:
                submit_case(client, case, record, retain)
            else:
                assert record.get('opened'), 'Readback cannot create or open an unconfirmed Job.'
            observe_case(client, case, record, retain)
            print('PASS API', case['id'], record['job_ref'], record['attempt_state'], flush=True)
    except BaseException as failure:
        summary['failure_type'] = type(failure).__name__
        retain()
        raise
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
