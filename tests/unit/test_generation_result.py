"""Check the public export boundary without model or transport dependencies."""

from dataclasses import dataclass
import json
import unittest

from magnet_provider.generation_result import GenerationResultTooLarge, generation_result_json


@dataclass(frozen=True)
class _Candidate:
    log_probability: float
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

    def test_limit_counts_actual_utf8_bytes_and_accepts_exact_limit(self):
        candidates = (_Candidate(-1.25),)
        result = _export(candidates)
        length = len(result.encode('utf-8'))
        self.assertGreater(length, len(result))
        self.assertEqual(_export(candidates, length), result)
        with self.assertRaises(GenerationResultTooLarge):
            _export(candidates, length - 1)

    def test_nonfinite_numbers_cannot_be_exported(self):
        for number in (float('nan'), float('inf'), -float('inf')):
            with self.subTest(number=number), self.assertRaises(ValueError):
                _export((_Candidate(number),))


def _export(candidates, maximum_bytes=786432):
    return generation_result_json(candidates, context={'schema_id': 'test.result.v1'},
        model_input={}, decode={}, seed=1, maximum_bytes=maximum_bytes)
