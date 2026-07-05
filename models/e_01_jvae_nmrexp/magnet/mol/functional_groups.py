"""
Canonical functional-group detection backed by a checked-in SMARTS table.

This module intentionally keeps the public API small:

- load the ordered SMARTS vocabulary from `functional_groups.tsv`
- validate it eagerly at import time
- expose deterministic name order for downstream feature vectors
- count or binarize substructure matches for one molecule at a time

Two details are easy to miss when reading only the TSV:

1. The source table contains duplicate names for distinct SMARTS patterns.
   We preserve both rows because they are chemically meaningful, and
   disambiguate them as `name`, `name_2`, `name_3`, ... in encounter order.
2. Match counts are literal substructure-match counts from RDKit. The patterns
   intentionally overlap, so the output is not a partition of the molecule into
   mutually exclusive labels.

The code fails fast on malformed TSV rows, invalid SMARTS, and invalid API
inputs because downstream consumers typically want fixed feature geometry, not
best-effort recovery.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Final

import torch
from rdkit import Chem
from rdkit.Chem.rdchem import Mol

from magnet.utils.without_rdkit_log import without_rdkit_log


_DATA_PATH: Final[Path] = Path(__file__).with_name("functional_groups.tsv")


def _load_functional_group_data(path: Path) -> tuple[dict[str, str], dict[str, Mol]]:
    if not path.is_file():
        raise FileNotFoundError(f"Missing functional group SMARTS table: {path}")

    ordered_smarts: dict[str, str] = {}
    ordered_patterns: dict[str, Mol] = {}
    duplicate_counts: dict[str, int] = {}

    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")

        expected_fields = ["name", "smarts"]
        if reader.fieldnames != expected_fields:
            raise ValueError(
                f"Expected TSV header {expected_fields!r} at {path}, got {reader.fieldnames!r}",
            )

        for row_idx, row in enumerate(reader, start=2):
            raw_name = row["name"].strip()
            smarts = row["smarts"].strip()

            if not raw_name:
                raise ValueError(f"Empty functional group name at {path}:{row_idx}")

            if not smarts:
                raise ValueError(f"Empty SMARTS for {raw_name!r} at {path}:{row_idx}")

            # The TSV deliberately contains repeated human-facing names for
            # different SMARTS rows. Keep every row, but make the exported keys
            # deterministic so tensor features stay stable across imports.
            seen = duplicate_counts.get(raw_name, 0)
            name = raw_name if seen == 0 else f"{raw_name}_{seen + 1}"
            duplicate_counts[raw_name] = seen + 1

            if name in ordered_smarts:
                raise AssertionError(f"Duplicate resolved functional group name {name!r} at {path}:{row_idx}")

            pattern = Chem.MolFromSmarts(smarts)

            if pattern is None:
                raise ValueError(
                    f"Invalid SMARTS for {name!r} at {path}:{row_idx}: {smarts!r}",
                )

            ordered_smarts[name] = smarts
            ordered_patterns[name] = pattern

    if not ordered_smarts:
        raise ValueError(f"No functional groups loaded from {path}")

    if len(ordered_smarts) != len(set(ordered_smarts)):
        raise AssertionError("Functional group names must be unique after duplicate resolution.")

    return ordered_smarts, ordered_patterns


# Import-time validation is intentional here: downstream callers rely on this
# vocabulary having fixed length and fixed order.
FUNCTIONAL_GROUP_SMARTS, _FUNCTIONAL_GROUP_PATTERNS = _load_functional_group_data(_DATA_PATH)
FUNCTIONAL_GROUP_NAMES: Final[tuple[str, ...]] = tuple(FUNCTIONAL_GROUP_SMARTS.keys())


def _resolve_mol(*, smiles: str | None, mol: Mol | None) -> Mol:
    if (smiles is None) == (mol is None):
        raise ValueError("Expected exactly one of `smiles` or `mol`.")

    if mol is not None:
        if not isinstance(mol, Mol):
            raise TypeError(f"Expected RDKit Mol for `mol`, got {type(mol)!r}")
        return mol

    assert smiles is not None

    if not isinstance(smiles, str):
        raise TypeError(f"Expected string for `smiles`, got {type(smiles)!r}")

    if not smiles.strip():
        raise ValueError("Expected non-empty `smiles` string.")

    with without_rdkit_log():
        parsed = Chem.MolFromSmiles(smiles)

    if parsed is None:
        raise ValueError(f"Invalid SMILES string: {smiles!r}")

    return parsed


def _count_matches(*, mol: Mol, binary: bool) -> dict[str, int]:
    counts: dict[str, int] = {}

    for name, pattern in _FUNCTIONAL_GROUP_PATTERNS.items():
        # RDKit may return multiple matches for one pattern, and different
        # patterns can overlap on the same atoms. That is expected: this is a
        # vocabulary of probes, not a disjoint atom typing.
        match_count = len(mol.GetSubstructMatches(pattern, useChirality=True))
        counts[name] = int(match_count > 0) if binary else int(match_count)

    return counts


def detect_functional_groups(
    smiles: str | None = None,
    mol: Mol | None = None,
    *,
    binary: bool = False,
    return_tensor: bool = False,
) -> dict[str, int] | torch.Tensor:
    """
    Detect functional groups from a SMILES string or RDKit molecule.

    The vocabulary and ordering are fixed by `functional_groups.tsv`.
    Duplicate names from the source table are disambiguated with `_2`, `_3`, ...
    suffixes in encounter order.

    When `binary=False`, values are raw RDKit substructure-match counts.
    When `binary=True`, each value is collapsed to a 0/1 presence flag while
    preserving the same canonical ordering.
    """

    resolved_mol = _resolve_mol(smiles=smiles, mol=mol)
    counts = _count_matches(mol=resolved_mol, binary=bool(binary))

    if return_tensor:
        return torch.tensor(
            [counts[name] for name in FUNCTIONAL_GROUP_NAMES],
            dtype=torch.int64,
        )

    return counts


def detect_functional_group_presence(
    smiles: str | None = None,
    mol: Mol | None = None,
    *,
    return_tensor: bool = False,
) -> dict[str, int] | torch.Tensor:
    """Return binary presence/absence flags in the canonical functional-group order."""

    return detect_functional_groups(
        smiles=smiles,
        mol=mol,
        binary=True,
        return_tensor=return_tensor,
    )
