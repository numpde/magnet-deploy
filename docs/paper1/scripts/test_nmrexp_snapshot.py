"""Fast dataset-free checks for the manuscript's configured snapshot inspector."""

from types import SimpleNamespace
import unittest

import nmrexp_snapshot as snapshot


class SourceBatch:
    def __init__(self, rows):
        self.rows = rows

    def to_pylist(self):
        return self.rows


class Source:
    def __init__(self, rows):
        self.rows = rows

    def iter_batches(self, *, columns, batch_size):
        assert columns == list(snapshot.RAW_COLUMNS) and batch_size == 256
        yield SourceBatch(self.rows)


class Values(list):
    def tolist(self):
        return list(self)


def entry(nucleus):
    return SimpleNamespace(
        nuc_ids=Values([nucleus, nucleus]),
        nmr_frequency_mhz=float("nan"),
        nmr_solvent_id=3,
        peak_count=2,
        shift_lo=Values([1.0, 2.0]),
        shift_hi=Values([1.0, 2.0]),
        integ=Values([1.0, 2.0]),
        j_vals=Values([[1.0], [2.0]]),
        mult_ids=Values([2, 1]),
    )


class SnapshotTests(unittest.TestCase):
    def test_original_examples_keep_unfiltered_source_fields(self):
        rows = []
        for nucleus in ("1H", "13C", "1H", "13C", "19F", "31P"):
            row = {name: None for name in snapshot.RAW_COLUMNS}
            row.update({"NMR_type": nucleus + " NMR", "SMILES": "CC",
                        "Filename": "source.pdf", "NMR_processed": [{"shift": 1.5}]})
            rows.append(row)
        examples = snapshot.original_examples(Source(rows))
        self.assertEqual([item["source_row"] for item in examples], list(range(6)))
        self.assertEqual(examples[0]["fields"]["NMR_processed"], [{"shift": 1.5}])
        self.assertEqual(examples[-1]["fields"]["Filename"], "source.pdf")

    def test_group_examples_are_selected_by_reported_nuclei(self):
        labels = ["13C", "19F", "1H"]
        dataset = [
            SimpleNamespace(smiles="pair-1", entries=[entry(2), entry(2), entry(0)]),
            SimpleNamespace(smiles="h", entries=[entry(2)]),
            SimpleNamespace(smiles="c", entries=[entry(0)]),
            SimpleNamespace(smiles="pair-2", entries=[entry(0), entry(2)]),
        ]
        examples = snapshot.grouped_examples(dataset, labels)
        self.assertEqual([row["kind"] for row in examples],
                         ["paired_hc", "paired_hc", "h_without_c", "c_without_h"])
        self.assertEqual(examples[0]["entry_examples"][0]["nucleus"], "1H")
        self.assertEqual(examples[0]["entry_examples"][1]["nucleus"], "13C")
        self.assertEqual(examples[0]["entry_examples"][1]["source_entry_index"], 2)
        self.assertEqual(examples[0]["entry_examples"][0]["frequency_mhz"],
                         {"nonfinite": "nan"})
        self.assertEqual(examples[0]["source_records"], 3)

    def test_preview_truncation_and_missing_measurements(self):
        result = snapshot.preview("X" * (snapshot.MAX_PREVIEW_CHARACTERS + 1))
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["json_prefix"]), snapshot.MAX_PREVIEW_CHARACTERS)
        self.assertEqual(snapshot.preview(float("nan")), {"nonfinite": "nan"})
        self.assertIsNone(snapshot.preview(None))

    def test_missing_requested_category_is_not_silently_ignored(self):
        with self.assertRaisesRegex(ValueError, "lacks requested example groups"):
            snapshot.grouped_examples(
                [SimpleNamespace(smiles="h", entries=[entry(2)])],
                ["13C", "19F", "1H"],
            )


if __name__ == "__main__":
    unittest.main()
