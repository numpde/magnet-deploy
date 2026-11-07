"""Recount archived Magnet-CHF paired-branch-generation.v1 reports.

Inputs are the two original JSON Git blobs, not spectra or model weights.
Usage: python3 recount_reports.py nmrexp.v1.json nmrbank.v1.json
No third-party packages or network access are required.

Only order-invariant, complete ten-candidate pool statistics are reported.
Per-molecule completion-gated exact-match histograms are indexed by the
number of matching terminated draws (0 through 10). Atom-count strata
use candidate_atom_count from the original reports, not inferred SMILES.
The original files retain ranking by a historical transition-score helper
whose post-EOS padding treatment is not validated. The reports do not store
the transition scores needed to correct ranking. Truncating candidate lists
would NOT measure generation with fewer draws or validated top-k selection.
This tool authenticates and recounts stored fields; it does not recalculate
chemical identity, rerun inference or reproduce model training.
"""

from __future__ import annotations

import argparse
from hashlib import sha1
import json
import math
from pathlib import Path

EXPECTED_BLOBS = {
    "nmrexp": "b8c042df53e6a25d8f923927cf0f53cc4940a116",
    "nmrbank": "6ca9341a7bad54d9501f684d7cfa80f4439ba798",
}
END_TOKEN_ID = 2
Z_95 = 1.959963984540054


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def read_report(path: Path, expected_blob: str) -> list[dict]:
    raw = path.read_bytes()
    actual = sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()
    require(actual == expected_blob,
            f"{path}: expected Git blob {expected_blob}, received {actual}")
    report = json.loads(raw)
    require(report["format"] == "magnet.paired-branch-generation.v1",
            f"{path}: unsupported report format")
    samples = report["samples"]
    require(len(samples) == 128, f"{path}: expected 128 reference molecules")
    for sample in samples:
        for branch in ("nmr", "gnn"):
            candidates = sample["branches"][branch]["candidates"]
            require(len(candidates) == 10,
                    f"{path}: expected ten candidates in {branch}")
            for candidate in candidates:
                for field in ("valid", "match", "match_no_stereo"):
                    require(type(candidate[field]) is bool,
                            f"{path}: {branch} candidate has non-boolean {field}")
                require(isinstance(candidate["token_ids"], list),
                        f"{path}: malformed token_ids")
    return samples


def wilson_95(successes: int, n: int) -> list[float]:
    p = successes / n
    z2 = Z_95 * Z_95
    center = (p + z2 / (2 * n)) / (1 + z2 / n)
    radius = Z_95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return [round(100 * (center - radius), 2),
            round(100 * (center + radius), 2)]


def count(samples: list[dict], branch: str) -> dict:
    candidates = [c for sample in samples
                  for c in sample["branches"][branch]["candidates"]]
    assert len(candidates) == 1280

    def eos(c: dict) -> bool:
        return END_TOKEN_ID in c["token_ids"]

    # The complete pool is invariant to the historical candidate ranking.
    full_pool_exact = sum(
        any(candidate["match"] for candidate in sample["branches"][branch]["candidates"])
        for sample in samples
    )
    full_pool_stereo_ignored = sum(
        any(candidate["match_no_stereo"]
            for candidate in sample["branches"][branch]["candidates"])
        for sample in samples
    )
    # Histogram index i counts references reconstructed in exactly i of ten
    # draws. Count only terminated, exact-matching draws.
    per_reference_draw_histogram = [0] * 11
    for sample in samples:
        completed_hits = sum(
            candidate["match"] and eos(candidate)
            for candidate in sample["branches"][branch]["candidates"]
        )
        per_reference_draw_histogram[completed_hits] += 1
    return {
        "exact_any_hit_10": full_pool_exact,
        "stereo_ignored_any_hit_10": full_pool_stereo_ignored,
        "completion_gated_exact_draws_per_reference_histogram":
            per_reference_draw_histogram,
        "valid_draws": sum(c["valid"] for c in candidates),
        "eos_draws": sum(eos(c) for c in candidates),
        "exact_matching_draws": sum(c["match"] for c in candidates),
        "exact_matching_draws_with_eos": sum(c["match"] and eos(c) for c in candidates),
        "stereo_ignored_matching_draws_with_eos":
            sum(c["match_no_stereo"] and eos(c) for c in candidates),
        "sum_distinct_canonical_molecules_per_reference": sum(
            len({c["canonical_smiles"] for c in sample["branches"][branch]["candidates"]
                 if c["canonical_smiles"] is not None})
            for sample in samples
        ),
    }


def recount(samples: list[dict]) -> dict:
    nmr = count(samples, "nmr")
    gnn = count(samples, "gnn")
    def has_charged_atom(sample: dict) -> bool:
        return any(entry["formal_charge"] != 0
                   for entry in sample["nmr_input"]["atom_inventory"]["entries"])

    charged_samples = [sample for sample in samples if has_charged_atom(sample)]
    neutral_identity_samples = [
        sample for sample in samples if not has_charged_atom(sample)
    ]
    charged = len(charged_samples)

    def subset_exact_any_hit_10(subset: list[dict], branch: str) -> int:
        return sum(any(candidate["match"]
                       for candidate in sample["branches"][branch]["candidates"])
                   for sample in subset)

    small = [sample for sample in samples if sample["candidate_atom_count"] <= 20]
    large = [sample for sample in samples if 21 <= sample["candidate_atom_count"] <= 32]
    require(len(small) + len(large) == len(samples),
            "reference atom counts outside 1--32 evaluation limits")

    def size_stratum(subset: list[dict]) -> dict:
        return {
            "molecules": len(subset),
            "nmr_exact_any_hit_10": subset_exact_any_hit_10(subset, "nmr"),
            "gnn_exact_any_hit_10": subset_exact_any_hit_10(subset, "gnn"),
        }
    isotopic = sum(any(e["isotope"] != 0
                       for e in s["nmr_input"]["atom_inventory"]["entries"])
                   for s in samples)
    paired = {"both": 0, "gnn_only": 0, "nmr_only": 0, "neither": 0}
    for sample in samples:
        n = any(c["match"] for c in sample["branches"]["nmr"]["candidates"])
        g = any(c["match"] for c in sample["branches"]["gnn"]["candidates"])
        paired["both" if n and g else "nmr_only" if n else "gnn_only" if g else "neither"] += 1
    return {
        "molecules": 128,
        "candidate_slots_per_branch": 1280,
        "reference_inventories_with_nonzero_atom_formal_charge": charged,
        "nmr_exact_any_hit_10_by_reference_charge": {
            "has_nonzero_atom_formal_charge": {
                "matching": subset_exact_any_hit_10(charged_samples, "nmr"),
                "total": charged,
            },
            "all_atom_formal_charges_zero": {
                "matching": subset_exact_any_hit_10(neutral_identity_samples, "nmr"),
                "total": len(neutral_identity_samples),
            },
        },
        "reference_inventories_with_nonzero_isotope": isotopic,
        "reference_atom_count_strata": {
            "at_most_20": size_stratum(small),
            "21_to_32": size_stratum(large),
        },
        "reference_strings_with_stereo_notation": sum(
            any(mark in s["reference"]["smiles"] for mark in ("@", "/", "\\"))
            for s in samples),
        "paired_exact_any_hit": paired,
        "nmr_exact_any_hit_10_95pct_wilson": wilson_95(nmr["exact_any_hit_10"], 128),
        "nmr": nmr,
        "gnn": gnn,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("nmrexp", type=Path, help="original NMRexp JSON blob")
    parser.add_argument("nmrbank", type=Path, help="original NMRBank JSON blob")
    args = parser.parse_args()
    result = {
        name: recount(read_report(getattr(args, name), blob))
        for name, blob in EXPECTED_BLOBS.items()
    }
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
