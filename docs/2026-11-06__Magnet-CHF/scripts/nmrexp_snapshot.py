#!/usr/bin/env python3
"""Inspect the original NMRexp v2 records and Magnet's grouped source without training.

Run in the existing Magnet data environment (pyarrow, polars, and Magnet on disk).
The generated source examples contain publication-derived data; review before sharing.

  python3 docs/2026-11-06__Magnet-CHF/scripts/nmrexp_snapshot.py --write
  python3 docs/2026-11-06__Magnet-CHF/scripts/nmrexp_snapshot.py --check

Output: reports/magnet-chf/nmrexp-snapshot/{snapshot.json,manifest.json,artifacts.sha256}.
The snapshot covers raw records, the parsed molecular grouping, and the pre-filter
80:10:10 molecular-key split. Model preparation and historical exposure are not
recomputed by this data inspection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile

SCRIPT = Path(__file__).resolve()
REPO = SCRIPT.parents[3]
DATASET_META = Path("src/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/meta.json")
RAW_COLUMNS = (
    "Filename", "SMILES", "Page_in_file_mol", "Page_in_file_para",
    "Location_in_page_mol", "Location_in_page_para", "NMR_type",
    "NMR_frequency", "NMR_solvent", "NMR_processed",
)
SOURCE_SAMPLE_COUNTS = {"1H": 2, "13C": 2, "19F": 1, "31P": 1, "11B": 1, "29Si": 1}
GROUP_SAMPLE_COUNTS = {"paired_hc": 2, "only_1h": 1, "only_13c": 1}
MAX_FIELD_CHARS = 4096


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n").encode("utf-8")


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def input_identity(path: Path) -> dict:
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": sha256_file(path)}


def safe_json(value):
    if isinstance(value, float) and not math.isfinite(value):
        return {"nonfinite_float": repr(value)}
    if isinstance(value, dict):
        return {str(key): safe_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_json(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def bounded_value(value):
    normalized = safe_json(value)
    compact = json.dumps(normalized, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if len(compact) <= MAX_FIELD_CHARS:
        return normalized
    return {"truncated": True, "json_characters": len(compact),
            "json_prefix": compact[:MAX_FIELD_CHARS]}


def source_examples(source_reader) -> list[dict]:
    """Use the original Parquet columns and source order; no molecule filters."""
    remaining = dict(SOURCE_SAMPLE_COUNTS)
    selected = []
    source_row_index = 0
    for batch in source_reader.iter_batches(columns=list(RAW_COLUMNS), batch_size=256):
        for record in batch.to_pylist():
            nucleus = str(record["NMR_type"]).split()[0]
            if remaining.get(nucleus, 0):
                selected.append({"source_row_index": source_row_index, "nucleus": nucleus,
                                 "fields": {key: bounded_value(record[key]) for key in RAW_COLUMNS}})
                remaining[nucleus] -= 1
            source_row_index += 1
        if not any(remaining.values()):
            break
    if any(remaining.values()):
        raise ValueError(f"Cannot sample original NMRexp records for nuclei: {remaining}")
    return selected


def nucleus_ids(entry: dict) -> set[int]:
    return {int(value) for value in entry["nuc_ids"]}


def grouped_entry_preview(entry: dict, index: int, id_to_label: list) -> dict:
    """Show a few peaks, preserving source entry and full peak counts."""
    names = ("shift_lo", "shift_hi", "integ", "j_vals", "mult_ids", "nuc_ids")
    return {
        "source_entry_index": index,
        "nuclei": sorted(id_to_label[value] for value in nucleus_ids(entry)),
        "nmr_frequency_mhz": safe_json(entry["nmr_frequency_mhz"]),
        "nmr_solvent_id": entry["nmr_solvent_id"],
        "peak_count": entry["peak_count"],
        "first_three_peaks": {name: safe_json(entry[name][:3]) for name in names},
    }


def grouped_examples(reader, id_to_label: list) -> list[dict]:
    """Use the same native lazy NMRExp reader as the E02 training pipeline."""
    selected = {name: [] for name in GROUP_SAMPLE_COUNTS}
    hydrogen_id = id_to_label.index("1H")
    carbon_id = id_to_label.index("13C")

    # The source is sorted by canonical isomeric SMILES. These are examples,
    # not a statistically representative sample or a training-eligible cohort.
    for batch in reader.rows.collect_batches(chunk_size=128, maintain_order=True, engine="streaming"):
        for row in batch.to_dicts():
            entries = row["entries"]
            ids = set().union(*(nucleus_ids(entry) for entry in entries))
            if hydrogen_id in ids and carbon_id in ids:
                group = "paired_hc"
            elif hydrogen_id in ids and carbon_id not in ids:
                group = "only_1h"
            elif carbon_id in ids and hydrogen_id not in ids:
                group = "only_13c"
            else:
                continue
            if len(selected[group]) == GROUP_SAMPLE_COUNTS[group]:
                continue
            previews = []
            for source_id in ((hydrogen_id, carbon_id) if group == "paired_hc" else
                              (hydrogen_id,) if group == "only_1h" else (carbon_id,)):
                index = next(i for i, entry in enumerate(entries) if source_id in nucleus_ids(entry))
                previews.append(grouped_entry_preview(entries[index], index, id_to_label))
            selected[group].append({"kind": group, "smiles": row["smiles"],
                                    "n_entries": row["n_entries"], "n_peaks": row["n_peaks"],
                                    "example_entries": previews})
        if all(len(selected[name]) == needed for name, needed in GROUP_SAMPLE_COUNTS.items()):
            break
    if any(len(selected[name]) != needed for name, needed in GROUP_SAMPLE_COUNTS.items()):
        raise ValueError(f"Cannot sample all grouped molecule categories: "
                         f"{ {name: len(rows) for name, rows in selected.items()} }")
    return [example for name in GROUP_SAMPLE_COUNTS for example in selected[name]]


def snapshot(*, metadata_path: Path, source_path: Path, grouped_path: Path):
    import polars as pl
    import pyarrow.parquet as pq
    from magnet.datasets_read._lazy_dataset import hash_range
    from magnet.datasets_read.nmrexp import NMRExpDataset

    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    nuc_vocab_path = metadata_path.with_name("nuc_vocab.json")
    vocab = json.loads(nuc_vocab_path.read_text(encoding="utf-8"))
    source_reader = pq.ParquetFile(source_path)
    grouped_reader = pq.ParquetFile(grouped_path)
    reader = NMRExpDataset(grouped_path)

    source_rows = source_reader.metadata.num_rows
    counts = {str(k): int(v) for k, v in vocab["counts"].items()}
    if source_rows != meta["stats_pass1"]["rows_seen"] or sum(counts.values()) != source_rows:
        raise ValueError("NMRexp source count differs from the recorded parse manifest or nucleus vocabulary")
    grouped = reader.rows.select("smiles", "n_entries", "n_peaks")
    totals = grouped.select(
        pl.len().alias("distinct_molecule_keys"),
        pl.col("n_entries").sum().alias("source_entries"),
        pl.col("n_peaks").sum().alias("parsed_peaks"),
        (pl.col("n_entries") >= 2).sum().alias("molecules_with_multiple_records"),
    ).collect(engine="streaming").to_dicts()[0]
    if (totals["distinct_molecule_keys"] != grouped_reader.metadata.num_rows
            or totals["source_entries"] != meta["stats_pass2"]["rows_good"]
            or totals["parsed_peaks"] != meta["stats_pass2"]["peaks_total"]):
        raise ValueError("Grouped NMRexp Parquet does not match its recorded parse counts")

    rows = grouped.select("smiles")
    splits = {}
    for name, (start, stop) in {
        "train": (0.0, 0.8), "validation": (0.8, 0.9), "test": (0.9, 1.0)
    }.items():
        selected = hash_range(rows, key_col="smiles", lower=start, upper=stop, seed="split-v1")
        splits[name] = selected.select(pl.len()).collect(engine="streaming").item()
    if sum(splits.values()) != totals["distinct_molecule_keys"]:
        raise ValueError("Pre-filter molecular split counts do not cover the parsed population")

    result = {
        "format": "magnet-chf.nmrexp-source-snapshot.v1",
        "scope": "Raw NMRexp source, grouped parsed molecules and pre-eligibility molecule split only",
        "source": {
            "rows": source_rows,
            "schema": str(source_reader.schema_arrow),
            "nucleus_record_counts_from_builder_vocabulary": counts,
            "record_examples": source_examples(source_reader),
        },
        "parsed_by_smiles": {
            "schema": str(grouped_reader.schema_arrow),
            "counts": totals,
            "pre_eligibility_split": splits,
            "split_key": "canonical isomeric SMILES; split-v1; 80:10:10",
            "source_provenance_fields_retained": meta["args"]["keep_trace"],
            "molecule_examples": grouped_examples(reader, vocab["id_to_label"]),
        },
        "limits": [
            "Original records are not independent molecules; the grouped source is not the final eligible cohort.",
            "Examples are the first qualifying rows in stored order, not representative samples.",
            "Model-specific both-nuclei, graph-size, preparation and GRIMACE eligibility filters were not rerun.",
            "Historical checkpoint stages and cumulative training exposure are not reconstructed.",
            "Source fields exceeding 4096 JSON characters are marked and truncated in previews.",
        ],
    }
    paths = {"source_parquet": source_path, "grouped_parquet": grouped_path,
             "builder_meta": metadata_path, "nucleus_vocab": nuc_vocab_path}
    return result, {name: input_identity(path) for name, path in paths.items()}


def expected_outputs(*, data: dict, inputs: dict) -> dict[str, bytes]:
    report = json_bytes(data)
    manifest = {
        "format": "magnet-chf.nmrexp-source-snapshot-manifest.v1",
        "inputs": inputs,
        "producer": {"script": str(SCRIPT.relative_to(REPO)), "sha256": sha256_file(SCRIPT)},
        "report": {"name": "snapshot.json", "bytes": len(report),
                   "sha256": hashlib.sha256(report).hexdigest()},
    }
    files = {"snapshot.json": report, "manifest.json": json_bytes(manifest)}
    files["artifacts.sha256"] = "".join(
        f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n"
        for name in sorted(files)
    ).encode("ascii")
    return files


def publish(directory: Path, files: dict[str, bytes], *, check: bool) -> None:
    if check:
        if not directory.is_dir():
            raise FileNotFoundError(f"Cannot check NMRexp snapshot: output directory is absent: {directory}")
        actual = {path.name for path in directory.iterdir()}
        if actual != set(files):
            raise ValueError(f"Cannot check NMRexp snapshot: file inventory differs in {directory}: {sorted(actual)}")
        for name, expected in files.items():
            if (directory / name).read_bytes() != expected:
                raise ValueError(f"Cannot check NMRexp snapshot: {directory / name} differs; rerun --write in a new directory")
        print(f"PASS: NMRexp snapshot and manifest match {directory}")
        return

    if directory.exists():
        raise FileExistsError(f"Cannot write NMRexp snapshot: {directory} already exists; use --check or choose --out-dir")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".nmrexp-snapshot-", dir=directory.parent) as work:
        staging = Path(work) / "snapshot"
        staging.mkdir()
        for name, contents in files.items():
            (staging / name).write_bytes(contents)
        staging.rename(directory)
    print(f"Wrote NMRexp snapshot and manifest: {directory}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--write", action="store_true")
    actions.add_argument("--check", action="store_true")
    parser.add_argument("--magnet-dir", type=Path,
                        default=Path(os.environ.get("MAGNET_DIR", REPO.parent / "magnet")),
                        help="existing Magnet checkout containing the NMRexp parsed dataset")
    parser.add_argument("--dataset-meta", type=Path,
                        help="override the pinned parsed-data meta.json location")
    parser.add_argument("--source-parquet", type=Path,
                        help="override the original source file location recorded by meta.json")
    parser.add_argument("--out-dir", type=Path, default=REPO / "reports/magnet-chf/nmrexp-snapshot")
    args = parser.parse_args()

    metadata_path = (args.dataset_meta or args.magnet_dir / DATASET_META).resolve()
    meta = json.loads(metadata_path.read_text(encoding="utf-8"))
    if len(meta["source_files"]) != 1:
        raise ValueError("Cannot inspect NMRexp: expected exactly one source Parquet file in the pinned builder metadata")
    source_path = (args.source_parquet or Path(meta["source_files"][0])).resolve()
    grouped_path = metadata_path.with_name("by_smiles.parquet")
    sys.path.insert(0, str(args.magnet_dir.resolve() / "src"))

    data, inputs = snapshot(metadata_path=metadata_path, source_path=source_path,
                            grouped_path=grouped_path)
    publish(args.out_dir.resolve(), expected_outputs(data=data, inputs=inputs), check=args.check)


if __name__ == "__main__":
    main()
