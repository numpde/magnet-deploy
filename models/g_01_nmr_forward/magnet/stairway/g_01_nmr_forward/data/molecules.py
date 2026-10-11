"""Build a molecular graph in the configured RDKit hydrogen view.

Provenance: ports F01's explicit/implicit RDKit hydrogen projection.
Adaptation: applies AddHs or RemoveHs before shared graph conversion and keeps
exact isotope identity in graph features and H selection. Reject unsupported
categories and lossy isotope encodings rather than changing their meaning.
Projection is shared with inference so returned atom correspondence describes
the exact molecule encoded for the model, not a separately parsed graph.
"""

from __future__ import annotations

import numpy as np
from rdkit import Chem

from magnet.mol.mol_graph_data import mol_to_graph
from magnet.mol.pyg_tools import (
    ATOM_RANGE, ATOM_SLICE, BOND_DIR, BOND_STEREO, BOND_TYPES, CHARGES, CHIRAL_TAGS,
    DEGREES, EXPL_HS, HYBRIDIZATIONS, IMPL_HS, RADICAL_ELECTRONS, graph_dict_to_pyg_dict,
)
from magnet.utils.misc import Require


class UnparseableG01SmilesError(ValueError):
    """RDKit cannot construct the predictor's sanitized molecular graph."""


class UnsupportedG01RadicalError(ValueError):
    """A source atom has a radical count the shared encoder cannot represent."""


class UnsupportedG01BondTypeError(ValueError):
    """A source bond has a type the shared encoder cannot represent."""


class UnsupportedG01FeatureError(ValueError):
    """A projected atom or bond feature cannot be retained by graph encoding."""


def project_molecule(smiles: str, *, hydrogen_view: str) -> Chem.Mol:
    """Construct the configured hydrogen view without normalizing atom order."""

    mol = Chem.MolFromSmiles(smiles)
    Require(mol is not None) | UnparseableG01SmilesError(f"graph_from_smiles: {smiles=}")

    match hydrogen_view:
        case "explicit":
            graph_mol = Chem.AddHs(Chem.Mol(mol), explicitOnly=False)
        case "implicit":
            graph_mol = Chem.RemoveHs(
                Chem.Mol(mol), implicitOnly=False, updateExplicitCount=False, sanitize=True,
            )
            for atom in graph_mol.GetAtoms():
                if n_implicit_h := atom.GetNumImplicitHs():
                    atom.SetNumExplicitHs(atom.GetNumExplicitHs() + n_implicit_h)
                    atom.SetNoImplicit(True)
            graph_mol.UpdatePropertyCache(strict=False)
        case _:
            raise ValueError(f"graph_from_smiles: {hydrogen_view=}")

    return graph_mol


def graph_from_molecule(mol: Chem.Mol, *, smiles: str) -> dict[str, np.ndarray]:
    """Encode a projected molecule without mutation; retain source diagnostics."""

    graph = mol_to_graph(mol, dangerously_skip_normalization=True)
    for atom_index, atom in enumerate(graph["atoms"]):
        radical_count = int(atom["num_radical_electrons"])
        if radical_count not in RADICAL_ELECTRONS:
            raise UnsupportedG01RadicalError(
                f"graph_from_smiles: {smiles=} {atom_index=} {radical_count=} ∉ {RADICAL_ELECTRONS}"
            )
    for source, target, bond in graph["bonds"]:
        bond_type = int(bond["bond_type"])
        if bond_type not in BOND_TYPES:
            bond_name = str(mol.GetBondBetweenAtoms(source, target).GetBondType())
            raise UnsupportedG01BondTypeError(
                f"graph_from_smiles: {smiles=} bond=({source}, {target}) {bond_type=} {bond_name=} ∉ {BOND_TYPES}"
            )
    # Existing dataset exclusion classes keep precedence over new feature failures.
    for atom_index, atom in enumerate(graph["atoms"]):
        for feature, vocabulary in (
            ("atomic_num", ATOM_RANGE), ("formal_charge", CHARGES),
            ("chiral_tag", CHIRAL_TAGS), ("atom_ex_h", EXPL_HS),
            ("atom_im_h", IMPL_HS), ("degree", DEGREES), ("hybridization", HYBRIDIZATIONS),
        ):
            value = atom[feature]
            if value not in vocabulary:
                raise UnsupportedG01FeatureError(
                    f"graph_from_molecule: {smiles=} {atom_index=} {feature=} {value=} "
                    f"has no shared graph-vocabulary representation",
                )
    for source, target, bond in graph["bonds"]:
        for feature, vocabulary in (("stereo", BOND_STEREO), ("bond_dir", BOND_DIR)):
            value = bond[feature]
            if value not in vocabulary:
                raise UnsupportedG01FeatureError(
                    f"graph_from_molecule: {smiles=} bond=({source}, {target}) {feature=} {value=} "
                    f"has no shared graph-vocabulary representation",
                )
    isotope_dtype = np.dtype(np.int16)
    isotope_bounds = np.iinfo(isotope_dtype)
    isotope_ids = tuple(int(atom["isotope"]) for atom in graph["atoms"])
    for atom_index, isotope_id in enumerate(isotope_ids):
        if not isotope_bounds.min <= isotope_id <= isotope_bounds.max:
            raise UnsupportedG01FeatureError(
                f"graph_from_molecule: cannot encode isotope identity at {atom_index=}; "
                f"{isotope_id=} is outside the integer identity array range.",
            )

    payload = graph_dict_to_pyg_dict(graph)
    for atom_index, isotope_id in enumerate(isotope_ids):
        # Python float comparison avoids NumPy rounding the integer operand too.
        if float(payload["x"][atom_index, ATOM_SLICE["isotope"][0]]) != isotope_id:
            raise UnsupportedG01FeatureError(
                f"graph_from_molecule: cannot encode isotope identity at {atom_index=}; "
                f"the shared graph feature cannot preserve {isotope_id=} exactly.",
            )
    payload["atom_isotope"] = np.fromiter(
        isotope_ids, dtype=isotope_dtype, count=len(isotope_ids),
    )
    return payload


def graph_from_smiles(smiles: str, *, hydrogen_view: str) -> dict[str, np.ndarray]:
    """Return graph arrays and H isotope identities in the selected RDKit view."""

    return graph_from_molecule(project_molecule(smiles, hydrogen_view=hydrogen_view), smiles=smiles)
