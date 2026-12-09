"""Behavioral checks for provider multiplicity and chemical identity."""

import importlib.util
from pathlib import Path
import sys
import unittest

spec = importlib.util.spec_from_file_location('job_counts', Path(__file__).with_name('job-counts.py'))
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class CountsTests(unittest.TestCase):
    def test_votes_identity_and_disjoint_filtering(self):
        report = module.ProviderReport('ChefNMR2', (
            module.Candidate('O=Cc1cc(OC)c(O)cc1', 2),
            module.Candidate('COc1cc(C=O)ccc1O', 3),
            module.Candidate('COc1ccc(C=O)cc1O', 4),
            module.Candidate('CCO', 5),
            module.Candidate('invalid', 6),
        ))
        counts = module.count_report(report)
        self.assertEqual((20, 6, 5, 9, 2, 5), (
            counts.before, counts.invalid, counts.wrong_formula,
            counts.retained, counts.distinct, counts.exact,
        ))
        self.assertEqual((module.REFERENCE_SMILES, 5), counts.structures[0])

    def test_empty_report(self):
        counts = module.count_report(module.ProviderReport('NMRPeak', ()))
        self.assertEqual(0, counts.before)
        self.assertIsNone(counts.first_returned)
        self.assertEqual([], counts.structures)

    def test_bad_votes_are_rejected_without_payload_disclosure(self):
        for votes in (True, 0, -1, '2', 1.5):
            with self.subTest(votes=votes), self.assertRaises(ValueError) as caught:
                module.parse_report({'elucidation': {'n_samples': 2, 'candidates': [
                    {'smiles': 'PRIVATE SENTINEL', 'votes': votes},
                ]}})
            self.assertNotIn('SENTINEL', str(caught.exception))
        with self.assertRaisesRegex(ValueError, 'sum'):
            module.parse_report({'elucidation': {'n_samples': 3, 'candidates': [
                {'smiles': 'CCO', 'votes': 2},
            ]}})

    def test_provider_roster_is_required(self):
        peak = {'schema_id': 'nmrpeak.structure_candidates.result.v1', 'candidates': []}
        with self.assertRaisesRegex(ValueError, 'one report each'):
            module.analyze([peak, peak, peak])
        with self.assertRaisesRegex(ValueError, 'supported report'):
            module.parse_report({'schema_id': 'unknown', 'candidates': []})


if __name__ == '__main__':
    unittest.main()
