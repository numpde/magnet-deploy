"""The full-API lane admits science and refuses duplicate mutation dispatch."""
import importlib.util
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

SPEC = importlib.util.spec_from_file_location('g01_public_api', '/test-suites/model_behavior/run_g01_public_api.py')
api = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = api
SPEC.loader.exec_module(api)


class G01PublicApiTests(unittest.TestCase):
    def test_six_fixed_cases_include_results_and_meaningful_refusals(self):
        cases = api.load_cases()
        self.assertEqual(len(cases), 6)
        self.assertEqual(sum(c['expect']['action'] == 'submit_interpretation' for c in cases), 3)
        self.assertEqual(cases[0]['expected_interpretation'], {'smiles': 'CCO', 'solvent': 'DMSO-d6'})
        self.assertEqual(cases[1]['expected_interpretation'], {'smiles': 'CO', 'solvent': 'CDCl3'})
        self.assertEqual(cases[2]['expected_interpretation']['smiles'], '[O-]C(=O)[C@@H]([NH3+])[13CH3]')

    def test_refusal_requires_expected_provider_failed_input_and_no_result(self):
        case = api.load_cases()[3]
        attempt = {'provider_ref': 'provider:target', 'state': 'failed',
                   'provider_failure': {'code': 'input_rejected', 'message': 'Ambiguous isomer: specify ethanol or ether.'}}
        self.assertEqual(api.verify_refusal(case, attempt, [], 'provider:target')['code'], 'input_rejected')
        for changed, results in ((attempt | {'state': 'cancelled'}, []),
                                 (attempt | {'provider_ref': 'provider:other'}, []),
                                 (attempt | {'provider_failure': {'code': 'runner_execution_failed', 'message': 'isomer'}}, []),
                                 (attempt | {'provider_failure': {'code': 'input_rejected', 'message': 'unavailable'}}, []),
                                 (attempt, [{'analysis_result_ref': 'unexpected'}])):
            with self.subTest(changed=changed, results=results), self.assertRaises(AssertionError):
                api.verify_refusal(case, changed, results, 'provider:target')

    def test_existing_operation_cannot_dispatch_creation_again(self):
        client = Mock()
        for state in ({'job_ref': 'job:original'}, {'creation_dispatched': True}):
            record = {'operation_ref': 'one-operation', **state}
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, 'already owns'):
                api.submit_case(client, api.load_cases()[0], record, lambda: None)
        client.request.assert_not_called()

    def test_closed_selection_and_exact_source_precede_open_and_no_retry_after_failure(self):
        case = api.load_cases()[0]
        record = {'operation_ref': 'operation:one', 'source_sha256': hashlib.sha256(case['source'].encode()).hexdigest()}
        client = Mock(project='project:one', provider='provider:target')
        def reply(label, method, path, **arguments):
            if label == 'create-closed':
                self.assertEqual(json.loads(arguments['body'])['state'], 'closed')
                return {'job_ref': 'job:one', 'replayed': False,
                        'specification_fingerprint': 'sha256:' + record['source_sha256']}
            if label == 'select-only-g01':
                self.assertEqual(json.loads(arguments['body']), {'provider_refs': ['provider:target']})
                return {'provider_refs': ['provider:target']}
            if label == 'verify-exact-source':
                return {'specification': case['source']}
            return {'job': {'job_ref': 'job:one', 'state': 'open'}}
        client.request.side_effect = reply
        api.submit_case(client, case, record, lambda: None)
        self.assertEqual([call.args[0] for call in client.request.call_args_list],
                         ['create-closed', 'select-only-g01', 'verify-exact-source', 'open'])
        self.assertTrue(record['opened'])
        client.request.reset_mock()
        with self.assertRaises(ValueError):
            api.submit_case(client, case, record, lambda: None)
        client.request.assert_not_called()
