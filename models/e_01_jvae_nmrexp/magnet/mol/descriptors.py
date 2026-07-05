"""
Curated RDKit molecular descriptors with an NMR-oriented partition.

This module is intentionally narrower than the full RDKit descriptor registry.
The goal is to expose a small, inspectable set of whole-molecule priors that
are plausibly useful for NMR tasks:

- extensive descriptors summarize "how much chemistry is present"
- intensive descriptors summarize "what kind of environment this molecule
  tends to create", usually through normalization by molecule size

Two design choices are deliberate:

1. The curated selection is expressed directly as callables in source so later
   edits are visible as ordinary diffs.
2. Descriptor names are derived from RDKit's registry or from the local helper
   function name, so there is only one authored source of truth.

This module is about coarse global priors. It is not a replacement for atomwise
features, graph structure, or explicit functional-group inventories.
"""

from __future__ import annotations

from collections import Counter
import math
from typing import Callable, Final

import torch
from rdkit import Chem
from rdkit.Chem import Descriptors
from rdkit.Chem.rdchem import Mol

from magnet.utils.without_rdkit_log import without_rdkit_log


RDKit_VERSION: Final[str] = "2025.09.2"

DescriptorFn = Callable[[Mol], float]


_RDKIT_DESCRIPTOR_NAME_BY_FN: Final[dict[DescriptorFn, str]] = {
    fn: name
    for (name, fn) in Descriptors.descList
}


def _resolve_mol(*, smiles: str | None, mol: Mol | None) -> Mol:
    """Return one validated RDKit molecule from either `smiles` or `mol`."""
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


def _require_finite(*, name: str, value: float) -> float:
    """Convert one descriptor value to float and reject NaN/inf eagerly."""
    value = float(value)

    if not math.isfinite(value):
        raise ValueError(f"Descriptor {name!r} returned non-finite value: {value!r}")

    return value


def _safe_ratio(*, num: float, den: float) -> float:
    """Compute one ratio while rejecting zero or negative denominators."""
    if den <= 0.0:
        raise ValueError(f"Expected positive denominator, got {den}")

    return float(num / den)


def _make_ratio_descriptor(
    *,
    name: str,
    numerator_fn: DescriptorFn,
    doc: str,
    denominator_fn: DescriptorFn = Descriptors.HeavyAtomCount,
) -> DescriptorFn:
    """Build a derived descriptor from a validated numerator/denominator pair."""
    def descriptor(mol: Mol) -> float:
        return _safe_ratio(
            num=float(numerator_fn(mol)),
            den=float(denominator_fn(mol)),
        )

    descriptor.__name__ = name
    descriptor.__doc__ = doc
    return descriptor


tpsa_per_heavy_atom = _make_ratio_descriptor(
    name="tpsa_per_heavy_atom",
    numerator_fn=Descriptors.TPSA,
    doc="""
    Polar surface area normalized by heavy-atom count.

    This keeps polarity in the intensive bucket instead of letting raw TPSA
    scale almost entirely with size.
    """,
)

heteroatom_fraction = _make_ratio_descriptor(
    name="heteroatom_fraction",
    numerator_fn=Descriptors.NumHeteroatoms,
    doc="Fraction of heavy atoms that are heteroatoms.",
)

h_acceptor_fraction = _make_ratio_descriptor(
    name="h_acceptor_fraction",
    numerator_fn=Descriptors.NumHAcceptors,
    doc="Hydrogen-bond acceptor count normalized by heavy-atom count.",
)

h_donor_fraction = _make_ratio_descriptor(
    name="h_donor_fraction",
    numerator_fn=Descriptors.NumHDonors,
    doc="Hydrogen-bond donor count normalized by heavy-atom count.",
)

aromatic_ring_density = _make_ratio_descriptor(
    name="aromatic_ring_density",
    numerator_fn=Descriptors.NumAromaticRings,
    doc="Aromatic ring burden normalized by heavy-atom count.",
)

rotatable_bond_fraction = _make_ratio_descriptor(
    name="rotatable_bond_fraction",
    numerator_fn=Descriptors.NumRotatableBonds,
    doc="Flexibility normalized by heavy-atom count.",
)

stereo_center_fraction = _make_ratio_descriptor(
    name="stereo_center_fraction",
    numerator_fn=Descriptors.NumAtomStereoCenters,
    doc="Stereo-center density per heavy atom.",
)


def descriptor_name(fn: DescriptorFn) -> str:
    """Resolve the exported descriptor name for one callable."""
    if fn in _RDKIT_DESCRIPTOR_NAME_BY_FN:
        return _RDKIT_DESCRIPTOR_NAME_BY_FN[fn]

    name = getattr(fn, "__name__", None)
    if not isinstance(name, str) or not name:
        raise TypeError(
            "Descriptor callables must be registered RDKit descriptors or define a non-empty `__name__`.",
        )

    return name


def _assert_unique_descriptor_names(*, fns: tuple[DescriptorFn, ...], label: str) -> None:
    """Fail if one descriptor tuple would export the same name twice."""
    counts = Counter(descriptor_name(fn) for fn in fns)
    duplicates = tuple(name for (name, count) in counts.items() if (count > 1))

    if duplicates:
        raise AssertionError(f"{label} contains duplicate descriptor names: {duplicates!r}")


EXTENSIVE_DESCRIPTORS: Final[tuple[DescriptorFn, ...]] = (
    # Coarse molecular size proxy; useful because larger systems usually
    # contain more distinct resonant environments.
    Descriptors.ExactMolWt,

    # Heavy-atom burden is a cleaner size measure than total atom count for
    # comparing molecules with very different hydrogen counts.
    Descriptors.HeavyAtomCount,

    # Very coarse global electron-count summary.
    Descriptors.NumValenceElectrons,

    # Heteroatom count tracks common deshielding motifs and lone-pair-rich
    # environments.
    Descriptors.NumHeteroatoms,

    # Exchangeable / hydrogen-bonding proton motifs.
    Descriptors.NumHDonors,

    # Electron-rich acceptor motifs adjacent to many shifted environments.
    Descriptors.NumHAcceptors,

    # Raw polar-surface load; intentionally kept extensive here, with a
    # normalized counterpart in the intensive block.
    Descriptors.TPSA,

    # Cyclicity matters for ring currents and conformational restriction.
    Descriptors.RingCount,

    # Aromatic ring count is directly relevant to ring-current effects.
    Descriptors.NumAromaticRings,

    # Separate saturated/aliphatic ring burden from aromatic burden.
    Descriptors.NumAliphaticRings,

    # Useful for rigid saturated scaffolds that are not aromatic.
    Descriptors.NumSaturatedRings,

    # Heteroaromatic systems often behave differently from simple arenes.
    Descriptors.NumAromaticHeterocycles,
    # Keep plain aromatic carbocycles explicit instead of folding them into one total.
    Descriptors.NumAromaticCarbocycles,

    # Conformational freedom proxy.
    Descriptors.NumRotatableBonds,

    # Amides are especially NMR-salient motifs.
    Descriptors.NumAmideBonds,

    # Bridgeheads mark compact constrained polycycles.
    Descriptors.NumBridgeheadAtoms,
    # Spiro junctions mark another distinct rigid topology.
    Descriptors.NumSpiroAtoms,

    # More stereocenters usually means more environment multiplicity.
    Descriptors.NumAtomStereoCenters,
)


INTENSIVE_DESCRIPTORS: Final[tuple[DescriptorFn, ...]] = (
    # Built-in size-normalized summary of aliphatic / saturated character.
    Descriptors.FractionCSP3,

    # Polar density rather than raw polar burden.
    tpsa_per_heavy_atom,

    # How heteroatom-rich the heavy-atom skeleton is.
    heteroatom_fraction,

    # Normalize donor / acceptor load so larger molecules do not dominate.
    h_acceptor_fraction,
    h_donor_fraction,

    # Aromatic burden normalized by molecule size rather than raw ring count.
    aromatic_ring_density,

    # Flexibility density rather than raw flexibility.
    rotatable_bond_fraction,

    # Stereo complexity density rather than raw stereo-center count.
    stereo_center_fraction,
)


ALL_DESCRIPTORS: Final[tuple[DescriptorFn, ...]] = (
    *EXTENSIVE_DESCRIPTORS,
    *INTENSIVE_DESCRIPTORS,
)


_assert_unique_descriptor_names(fns=ALL_DESCRIPTORS, label="ALL_DESCRIPTORS")


def descriptor_names(*, fns: tuple[DescriptorFn, ...] = ALL_DESCRIPTORS) -> tuple[str, ...]:
    """Return descriptor names in the same order as the given descriptor tuple."""
    _assert_unique_descriptor_names(fns=fns, label="fns")
    return tuple(descriptor_name(fn) for fn in fns)


def descriptor_registry(*, fns: tuple[DescriptorFn, ...] = ALL_DESCRIPTORS) -> dict[str, DescriptorFn]:
    """Return a name-to-callable registry for the given descriptor tuple."""
    return dict(zip(descriptor_names(fns=fns), fns, strict=True))


def compute_molecular_descriptors(
    smiles: str | None = None,
    mol: Mol | None = None,
    *,
    fns: tuple[DescriptorFn, ...] = ALL_DESCRIPTORS,
    return_tensor: bool = False,
) -> dict[str, float] | torch.Tensor:
    """
    Compute descriptors in the canonical order of the given descriptor tuple.

    By default this uses `ALL_DESCRIPTORS`, whose order is:
    1. `EXTENSIVE_DESCRIPTORS`
    2. `INTENSIVE_DESCRIPTORS`
    """
    resolved_mol = _resolve_mol(smiles=smiles, mol=mol)
    _assert_unique_descriptor_names(fns=fns, label="fns")
    items: list[tuple[str, float]] = []

    for fn in fns:
        name = descriptor_name(fn)
        value = _require_finite(name=name, value=float(fn(resolved_mol)))
        items.append((name, value))

    if return_tensor:
        return torch.tensor([value for (_, value) in items], dtype=torch.float32)

    return dict(items)
