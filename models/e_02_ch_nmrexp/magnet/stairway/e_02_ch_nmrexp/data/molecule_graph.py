"""E02 atom identities layered onto the shared molecular-graph encoding."""

from __future__ import annotations

import numpy as np

from magnet.mol.pyg_tools import (
    ATOM_SLICE,
    ATOM_VOCAB_SIZES,
    ATOM_VOCAB_SIZES_TOTAL,
    CHARGES,
    graph_dict_to_pyg_dict,
)

E02_ATOM_SLICE = ATOM_SLICE
E02_ATOM_FEATURE_DIM = ATOM_VOCAB_SIZES_TOTAL
E02_ATOM_Z_MAX = ATOM_VOCAB_SIZES["atomic_num"]
# NMRExp's retained isotope labels fit direct mass-number ids 0..131. This is
# also the embedding-table contract, so preprocessing rejects a larger label
# before the payload can enter the memoized dataset.
E02_ISOTOPE_MAX = 131

# These are the graph-node facts that identify NMR candidate atoms. Hydrogen
# attachment counts stay in `x`: they describe local graph structure rather
# than atom identity.
ATOM_IDENTITY_FIELD_NAMES = (
    "atom_z",
    "atom_isotope",
    "atom_formal_charge",
)


class UnsupportedE02GraphError(ValueError):
    """The source graph cannot be represented by E02's fixed vocabulary."""


class UnsupportedE02AtomIdentityError(UnsupportedE02GraphError):
    """An atom identity cannot be represented by E02 candidate embeddings."""


def atom_identity_from_graph(graph: dict) -> dict[str, np.ndarray]:
    """Return the E02 candidate identity of every graph atom in graph order."""

    atoms = graph["atoms"]
    atomic_numbers = np.fromiter(
        (int(atom["atomic_num"]) for atom in atoms),
        dtype=np.int16,
        count=len(atoms),
    )
    isotopes = np.fromiter(
        (int(atom["isotope"]) for atom in atoms),
        dtype=np.int64,
        count=len(atoms),
    )
    formal_charges = np.fromiter(
        (int(atom["formal_charge"]) for atom in atoms),
        dtype=np.int16,
        count=len(atoms),
    )

    unsupported_atomic_numbers = atomic_numbers[
        (atomic_numbers < 1) | (atomic_numbers > E02_ATOM_Z_MAX)
    ]
    if unsupported_atomic_numbers.size:
        raise UnsupportedE02AtomIdentityError(
            f"E02 atom identity contains atomic_number={int(unsupported_atomic_numbers[0])}; "
            f"supported values are 1..{E02_ATOM_Z_MAX}.",
        )

    unsupported_isotopes = isotopes[(isotopes < 0) | (isotopes > E02_ISOTOPE_MAX)]
    if unsupported_isotopes.size:
        raise UnsupportedE02AtomIdentityError(
            f"E02 atom identity contains isotope={int(unsupported_isotopes[0])}; "
            f"supported values are 0..{E02_ISOTOPE_MAX}.",
        )

    unsupported_formal_charges = formal_charges[~np.isin(formal_charges, CHARGES)]
    if unsupported_formal_charges.size:
        raise UnsupportedE02AtomIdentityError(
            f"E02 atom identity contains formal_charge={int(unsupported_formal_charges[0])}; "
            f"supported values are {CHARGES}.",
        )

    return {
        "atom_z": atomic_numbers,
        "atom_isotope": isotopes.astype(np.uint16),
        "atom_formal_charge": formal_charges.astype(np.int8),
    }


def graph_dict_to_e02_payload(graph: dict) -> dict[str, np.ndarray]:
    """Attach E02 candidate identities to the shared graph payload."""

    identity = atom_identity_from_graph(graph)
    try:
        payload = graph_dict_to_pyg_dict(graph)
    except ValueError as error:
        raise UnsupportedE02GraphError(
            "E02 graph contains an atom or bond outside the shared feature vocabulary.",
        ) from error

    return {
        **payload,
        "atom_isotope": identity["atom_isotope"],
        "atom_formal_charge": identity["atom_formal_charge"],
    }
