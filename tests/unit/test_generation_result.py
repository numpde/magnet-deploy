"""Check the public export boundary without model or transport dependencies."""

from dataclasses import dataclass
import json
import unittest
from provider_core.result_verbosity import ResultVerbosity

from magnet_provider.generation_result import generation_result
from magnet_provider.report import JsonReportCodec


@dataclass(frozen=True)
class _Candidate:
    log_probability: float
    token_count: int = 2
    terminated: bool = True
    additional_scientific_field: tuple[int, ...] = (2, 0, 0)

    @property
    def text(self):
        return 'Cé"\\'


class GenerationResultTests(unittest.TestCase):
    def test_export_retains_order_new_fields_and_finite_numbers(self):
        result = json.loads(_export((_Candidate(-3.5), _Candidate(-1.25))))
        self.assertEqual([row['log_probability'] for row in result['candidates']], [-3.5, -1.25])
        self.assertEqual(result['candidates'][0]['additional_scientific_field'], [2, 0, 0])
        self.assertEqual(result['candidates'][0]['smiles'], 'Cé"\\')
        self.assertEqual(result['schema_id'], 'test.result.v1')

    def test_stored_scientific_field_takes_precedence_over_derived_display(self):
        @dataclass(frozen=True)
        class EvolvedCandidate(_Candidate):
            smiles: str = "[CH4]"

        exported = json.loads(_export((EvolvedCandidate(-1.25),)))
        self.assertEqual(exported["candidates"][0]["smiles"], "[CH4]")

    def test_levels_filter_fields_without_changing_candidate_values_or_order(self):
        candidates = (_Candidate(-3.5, token_count=2, terminated=True), _Candidate(-1.25, token_count=5, terminated=False))
        documents = {level: json.loads(_export(candidates, verbosity=level)) for level in ResultVerbosity}
        low = documents[ResultVerbosity.LOW]
        medium = documents[ResultVerbosity.MEDIUM]
        full = documents[ResultVerbosity.MAX]
        self.assertEqual(set(low), {"schema_id", "provider_attempt_key", "branch", "interpretation", "decode", "seed", "verbosity", "candidates"})
        self.assertEqual(set(medium), set(low) | {"model_input"})
        self.assertTrue(full["future_context"])
        for level, document in documents.items():
            self.assertEqual(document["verbosity"], level.value)
            self.assertEqual(len(document["candidates"]), len(candidates))
            for index, row in enumerate(document["candidates"]):
                self.assertEqual(row, {k: full["candidates"][index][k] for k in row})
                if level is not ResultVerbosity.MAX:
                    self.assertEqual(set(row), {"smiles", "log_probability", "token_count", "terminated"})

    def test_nonfinite_numbers_cannot_be_exported(self):
        for number in (float('nan'), float('inf'), -float('inf')):
            with self.subTest(number=number), self.assertRaises(ValueError):
                _export((_Candidate(number),))


def _export(candidates, verbosity=ResultVerbosity.MAX):
    document = generation_result(candidates, context={'schema_id': 'test.result.v1', 'provider_attempt_key': 'test', 'interpretation': {'model': 'fixture'}, 'future_context': True},
        model_input={}, decode={}, seed=1, verbosity=verbosity)
    return JsonReportCodec('test.result.v1').encode(document)
