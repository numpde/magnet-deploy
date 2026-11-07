"""Recount archived Magnet-CHF paired-branch-generation.v1 reports.

Inputs are the two original JSON Git blobs, not spectra or model weights.
Usage: python3 recount_reports.py nmrexp.v1.json nmrbank.v1.json
No third-party packages or network access are required.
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
BUDGETS = (1, 3, 5, 10)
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

    budget = {}
    for k in BUDGETS:
        budget[str(k)] = {
            "exact": sum(any(c["match"] for c in sample["branches"][branch]["candidates"][:k])
                         for sample in samples),
            "stereo_ignored": sum(any(c["match_no_stereo"] for c in sample["branches"][branch]["candidates"][:k])
                                  for sample in samples),
        }
    return {
        "any_hit_by_k": budget,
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
    charged = sum(any(e["formal_charge"] != 0
                      for e in s["nmr_input"]["atom_inventory"]["entries"])
                  for s in samples)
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
        "reference_inventories_with_nonzero_isotope": isotopic,
        "reference_strings_with_stereo_notation": sum(
            any(mark in s["reference"]["smiles"] for mark in ("@", "/", "\\"))
            for s in samples),
        "paired_exact_any_hit": paired,
        "nmr_exact_any_hit_95pct_wilson": wilson_95(nmr["any_hit_by_k"]["10"]["exact"], 128),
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
