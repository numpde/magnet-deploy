#!/usr/bin/env python3
"""Snapshot NMRexp v2 source records and E02's configured molecular dataset.

Run without arguments in the existing Magnet environment:
    python3 docs/2026-11-06__Magnet-CHF/scripts/nmrexp_snapshot.py

The original Parquet is identified by the parser's recorded source metadata;
Magnet's Hydra config owns the parsed dataset, nuclei and molecular split.
Output is a new E02 analysis/results/stats/nmrexp_snapshot/ run directory.
The snapshots contain excerpts of published records: review before sharing.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sys

SCRIPT = Path(__file__).resolve()
DEPLOY_ROOT = SCRIPT.parents[3]
MAGNET_ROOT = DEPLOY_ROOT.parent / "magnet"
RAW_COLUMNS = (
    "Filename", "SMILES", "Page_in_file_mol", "Page_in_file_para",
    "Location_in_page_mol", "Location_in_page_para", "NMR_type",
    "NMR_frequency", "NMR_solvent", "NMR_processed",
)
RAW_QUOTA = {"1H": 2, "13C": 2, "19F": 1, "31P": 1}
GROUP_QUOTA = {"paired_hc": 2, "h_without_c": 1, "c_without_h": 1}
MAX_PREVIEW_CHARACTERS = 2048


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def preview(value):
    """Bound original record excerpts and encode missing/nonfinite values."""
    def serializable(item):
        if isinstance(item, float) and not math.isfinite(item):
            return {"nonfinite": repr(item)}
        if isinstance(item, dict):
            return {str(key): serializable(v) for key, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [serializable(v) for v in item]
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        return str(item)

    result = serializable(value)
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)
    if len(encoded) > MAX_PREVIEW_CHARACTERS:
        return {"truncated": True, "characters": len(encoded),
                "json_prefix": encoded[:MAX_PREVIEW_CHARACTERS]}
    return result


def original_examples(parquet) -> list[dict]:
    """Arrow reads the original source; E02 has no raw-record dataset class."""
    remaining = RAW_QUOTA.copy()
    examples = []
    position = 0
    for batch in parquet.iter_batches(columns=list(RAW_COLUMNS), batch_size=256):
        for row in batch.to_pylist():
            nucleus = str(row["NMR_type"]).split()[0]
            if remaining.get(nucleus, 0):
                examples.append({
                    "source_row": position,
                    "nucleus": nucleus,
                    "fields": {name: preview(row[name]) for name in RAW_COLUMNS},
                })
                remaining[nucleus] -= 1
            position += 1
        if not any(remaining.values()):
            break
    if any(remaining.values()):
        raise ValueError(f"Original NMRexp source lacks requested examples: {remaining}")
    return examples


def grouped_examples(dataset, labels: list[str]) -> list[dict]:
    """Use the E02 source dataset before molecule/NMR preparation transforms."""
    h_id, c_id = (labels.index(nucleus) for nucleus in ("1H", "13C"))
    selected = {kind: [] for kind in GROUP_QUOTA}
    for sample in dataset:
        present = {int(nuc) for entry in sample.entries for nuc in entry.nuc_ids}
        if {h_id, c_id} <= present:
            kind = "paired_hc"
        elif h_id in present:
            kind = "h_without_c"
        elif c_id in present:
            kind = "c_without_h"
        else:
            continue
        if len(selected[kind]) == GROUP_QUOTA[kind]:
            continue
        entry_examples = []
        needed = (h_id, c_id) if kind == "paired_hc" else (h_id,) if kind == "h_without_c" else (c_id,)
        for source_nucleus in needed:
            index, entry = next(
                (index, entry) for index, entry in enumerate(sample.entries)
                if source_nucleus in {int(n) for n in entry.nuc_ids}
            )
            entry_examples.append({
                "source_entry_index": index,
                "nucleus": labels[source_nucleus],
                "peak_count": int(entry.peak_count),
                "solvent_id": int(entry.nmr_solvent_id),
                "frequency_mhz": preview(float(entry.nmr_frequency_mhz)),
                "first_three_peaks": {
                    name: preview(getattr(entry, name)[:3].tolist())
                    for name in ("shift_lo", "shift_hi", "integ", "j_vals", "mult_ids")
                },
            })
        selected[kind].append({
            "kind": kind,
            "smiles": sample.smiles,
            "source_records": len(sample.entries),
            "entry_examples": entry_examples,
        })
        if all(len(selected[kind]) == required for kind, required in GROUP_QUOTA.items()):
            break
    if any(len(selected[kind]) != required for kind, required in GROUP_QUOTA.items()):
        raise ValueError(f"Parsed E02 dataset lacks requested example groups: "
                         f"{ {kind: len(rows) for kind, rows in selected.items()} }")
    return [example for kind in GROUP_QUOTA for example in selected[kind]]


def main() -> None:
    if len(sys.argv) != 1:
        raise SystemExit("nmrexp_snapshot.py takes no arguments")

    sys.path.insert(0, str(MAGNET_ROOT / "src"))
    from magnet.stairway.e_02_ch_nmrexp.main import apply_envs, load_config

    cfg = load_config(overrides=["data=nmrexp-hc"])
    apply_envs(cfg)

    import polars as pl
    import pyarrow.parquet as pq
    from omegaconf import OmegaConf
    from magnet import PATHS
    from magnet.datasets_read._lazy_dataset import apply_hash_selection
    from magnet.datasets_read.nmrexp import NMRExpDataset
    from magnet.stairway.e_02_ch_nmrexp.analysis._profile_common import (
        data_metadata, git_metadata, prepare_analysis_out_dir, write_json,
    )
    from magnet.stairway.e_02_ch_nmrexp.data.dataset import E02ChNmrexpDataset
    from magnet.utils.files import resolve_path

    # Stable source order is required when examples are chosen by first occurrence.
    cfg.dataset.polars.collect_maintain_order = True
    source = Path(resolve_path(cfg.dataset.source.nmrexp.init.path, base=PATHS.DATASETS))
    vocab_path = Path(resolve_path(cfg.nmr_vocab.path, base=PATHS.DATASETS))
    meta_path = source.with_name("meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if len(meta["source_files"]) != 1:
        raise ValueError("NMRexp parser metadata must identify exactly one original source file")
    original = Path(meta["source_files"][0])
    vocab = json.loads(vocab_path.read_text(encoding="utf-8"))
    parsed = NMRExpDataset(path=source, assume_sorted=cfg.dataset.source.nmrexp.init.assume_sorted)
    source_file = pq.ParquetFile(original)

    rows = parsed.rows.select("smiles", "n_entries", "n_peaks")
    totals = rows.select(
        pl.len().alias("distinct_molecular_keys"),
        pl.col("n_entries").sum().alias("source_records"),
        pl.col("n_peaks").sum().alias("parsed_peaks"),
    ).collect(engine="streaming").to_dicts()[0]
    if (source_file.metadata.num_rows != meta["stats_pass1"]["rows_seen"]
            or totals["source_records"] != meta["stats_pass2"]["rows_good"]
            or totals["parsed_peaks"] != meta["stats_pass2"]["peaks_total"]):
        raise ValueError("Source and grouped NMRexp counts disagree with parser metadata")

    split = {}
    for phase in ("train", "val", "test"):
        view = cfg.dataset.views[phase]
        selected = apply_hash_selection(rows, partition=view.partition, subsample=view.subsample)
        split[phase] = selected.select(pl.len()).collect(engine="streaming").item()
    if sum(split.values()) != totals["distinct_molecular_keys"]:
        raise ValueError("Configured molecular split does not cover the grouped source")

    raw_samples = original_examples(source_file)
    grouped_samples = grouped_examples(
        E02ChNmrexpDataset(cfg=cfg.dataset, phase="train", prepared_mol=None),
        vocab["id_to_label"],
    )
    summary = {
        "format": "magnet-chf.nmrexp-source-snapshot.v2",
        "scope": "Original NMRexp records and configured grouped source before model eligibility filters",
        "original_source": {
            "record_count": source_file.metadata.num_rows,
            "nucleus_counts": vocab["counts"],
            "schema": str(source_file.schema_arrow),
            "examples": raw_samples,
        },
        "parsed_source": {
            "schema": str(parsed.rows.collect_schema()),
            "counts": totals,
            "configured_pre_eligibility_split": split,
            "examples_from_train_partition_before_filters": grouped_samples,
        },
        "limits": [
            "Source records are not distinct molecules; the grouped source is not a training-eligible cohort.",
            "Example selection follows stored order, not random or representative sampling.",
            "No both-nuclei, graph-size, molecular-preparation or GRIMACE filters were applied.",
            "No cumulative training exposure or historical checkpoint ancestry was reconstructed.",
        ],
    }
    inputs = {
        name: {"path": str(path), "bytes": path.stat().st_size, "sha256": digest(path)}
        for name, path in {
            "original_parquet": original, "grouped_parquet": source,
            "parser_metadata": meta_path, "nucleus_vocabulary": vocab_path,
        }.items()
    }
    git = git_metadata()
    root = MAGNET_ROOT / "src/magnet/stairway/e_02_ch_nmrexp/analysis/results"
    out = prepare_analysis_out_dir(
        out_root=root, out_dir=None, overwrite=False, family="stats",
        script_name="nmrexp_snapshot", phase="source", overrides=["data=nmrexp-hc"],
        git=git, data=data_metadata(cfg),
    )
    OmegaConf.save(config=cfg, f=out / "config.yaml", resolve=True)
    write_json(out / "snapshot.json", summary)
    write_json(out / "manifest.json", {
        "format": "magnet-chf.nmrexp-source-manifest.v2",
        "git": git,
        "inputs": inputs,
        "script": {"path": str(SCRIPT.relative_to(DEPLOY_ROOT)), "sha256": digest(SCRIPT)},
        "outputs": {
            name: {"sha256": digest(out / name), "bytes": (out / name).stat().st_size}
            for name in ("config.yaml", "snapshot.json")
        },
    })
    print(f"snapshot={out}")


if __name__ == "__main__":
    main()
