"""No-dataset checks for the NMRexp snapshot output and sampling boundaries."""

import hashlib
from pathlib import Path
import tempfile
import unittest

import nmrexp_snapshot as module


class Batch:
    def __init__(self, rows):
        self.rows = rows

    def to_pylist(self):
        return self.rows

    def to_dicts(self):
        return self.rows


class SourceReader:
    def __init__(self, rows):
        self.rows = rows

    def iter_batches(self, *, columns, batch_size):
        assert columns == list(module.RAW_COLUMNS)
        assert batch_size == 256
        yield Batch(self.rows)


class GroupedRows:
    def __init__(self, rows):
        self.rows = rows

    def collect_batches(self, *, chunk_size, maintain_order, engine):
        assert (chunk_size, maintain_order, engine) == (128, True, "streaming")
        yield Batch(self.rows)


class GroupedReader:
    def __init__(self, rows):
        self.rows = GroupedRows(rows)


class SnapshotTests(unittest.TestCase):
    def test_raw_examples_keep_provenance_and_original_fields(self):
        rows = []
        for nucleus in ("1H", "13C", "1H", "13C", "19F", "31P", "11B", "29Si"):
            row = {name: None for name in module.RAW_COLUMNS}
            row.update({"NMR_type": f"{nucleus} NMR", "SMILES": "CC", "Filename": "article.pdf",
                        "NMR_processed": [{"shift": 1.5}]})
            rows.append(row)
        examples = module.source_examples(SourceReader(rows))
        self.assertEqual([x["source_row_index"] for x in examples], list(range(8)))
        self.assertEqual(examples[0]["fields"]["NMR_processed"], [{"shift": 1.5}])
        self.assertEqual(examples[1]["fields"]["Filename"], "article.pdf")

    def test_grouped_examples_are_distinct_from_raw_records(self):
        labels = ["13C", "19F", "1H"]

        def entry(id):
            return {"nuc_ids": [id, id], "nmr_frequency_mhz": float("nan"),
                    "nmr_solvent_id": 3, "peak_count": 2, "shift_lo": [1.0, 2.0],
                    "shift_hi": [1.1, 2.1], "integ": [1, 2], "j_vals": [[1], [2]],
                    "mult_ids": [2, 1]}

        specs = [("paired", [entry(2), entry(0)]), ("h", [entry(2)]),
                 ("c", [entry(0)]), ("paired2", [entry(0), entry(2)])]
        rows = [{"smiles": name, "n_entries": len(entries), "n_peaks": 2 * len(entries),
                 "entries": entries} for name, entries in specs]
        examples = module.grouped_examples(GroupedReader(rows), labels)
        self.assertEqual([r["kind"] for r in examples], ["paired_hc", "paired_hc", "only_1h", "only_13c"])
        self.assertEqual(examples[0]["example_entries"][0]["nuclei"], ["1H"])
        self.assertEqual(examples[0]["example_entries"][1]["nuclei"], ["13C"])
        self.assertEqual(examples[0]["example_entries"][0]["nmr_frequency_mhz"],
                         {"nonfinite_float": "nan"})

    def test_large_fields_are_explicitly_truncated(self):
        result = module.bounded_value("X" * (module.MAX_FIELD_CHARS + 1))
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["json_prefix"]), module.MAX_FIELD_CHARS)
        self.assertGreater(result["json_characters"], module.MAX_FIELD_CHARS)

    def test_write_and_no_write_check_with_checksums(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            report = module.json_bytes({"format": "example"})
            manifest = module.json_bytes({"report_sha256": hashlib.sha256(report).hexdigest()})
            files = {"snapshot.json": report, "manifest.json": manifest,
                     "artifacts.sha256": b"".join(
                         f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode()
                         for name, data in sorted({"snapshot.json": report,
                                                   "manifest.json": manifest}.items()))}
            destination = root / "reports"
            module.publish(destination, files, check=False)
            before = {name: (destination / name).stat().st_mtime_ns for name in files}
            module.publish(destination, files, check=True)
            self.assertEqual(before, {name: (destination / name).stat().st_mtime_ns for name in files})
            with self.assertRaises(FileExistsError):
                module.publish(destination, files, check=False)
            (destination / "snapshot.json").write_text("modified\n")
            with self.assertRaisesRegex(ValueError, "differs"):
                module.publish(destination, files, check=True)


if __name__ == "__main__":
    unittest.main()
