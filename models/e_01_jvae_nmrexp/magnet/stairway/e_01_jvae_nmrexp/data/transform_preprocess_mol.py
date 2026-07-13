"""Deterministic molecule preprocessing before memoization."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import grimace
import numpy as np
from rdkit import Chem
from torch.utils.data import IterableDataset

from magnet import log
from magnet.mol.mol_graph_data import mol_to_graph
from magnet.mol.pyg_tools import graph_dict_to_pyg_dict
from magnet.utils import timing
from magnet.utils.misc import Require


@dataclass(frozen=True, slots=True)
class PreprocessedMol:
    """Memoizable molecule payload shared by graph collation and GRIMACE."""

    graph: dict[str, np.ndarray]
    grimace_prepared_mol: bytes
    grimace_flags: dict[str, bool]


@dataclass(frozen=True, slots=True)
class GraphAtomCaps:
    """
    Accept or reject a molecule by optional atom-count limits.

    `max_heavy_atoms` compares against `mol.GetNumHeavyAtoms()`.
    `max_any_atoms` compares against `mol.GetNumAtoms()`.

    The result depends on the molecule representation passed in:

    - methane with explicit H rows: `GetNumAtoms() == 5`
    - methane with Hs stored on carbon: `GetNumAtoms() == 1`
    - both methane representations: `GetNumHeavyAtoms() == 1`

    Hydrogens that RDKit keeps as real atoms, such as isotope hydrogens, count
    toward `GetNumAtoms()` too.
    """

    max_any_atoms: int | None
    max_heavy_atoms: int | None

    def __post_init__(self) -> None:
        for name in ("max_any_atoms", "max_heavy_atoms"):
            value = getattr(self, name)

            if value is not None:
                Require(type(value) is int) | TypeError(f"{name}={value!r}")
                Require(value >= 1) | ValueError(f"{name}={value!r}")

    def accepts(self, mol) -> bool:
        if self.max_heavy_atoms is not None:
            if self.max_heavy_atoms < mol.GetNumHeavyAtoms():
                return False

        if self.max_any_atoms is not None:
            if self.max_any_atoms < mol.GetNumAtoms():
                return False

        return True


class MoleculeAtomCapError(ValueError):
    """Raised when the configured graph molecule view exceeds atom caps."""


def mol_with_hydrogen_view(mol, *, h: str):
    """
    Return the requested graph-safe hydrogen view of one molecule.

    The graph path cannot consume arbitrary RDKit implicit-H counters. The
    implicit view therefore keeps the compact heavy-atom row count while moving
    implicit-H counts into explicit-H feature fields on those rows.
    """

    mol = Chem.Mol(mol)

    match h:
        case "explicit":
            return Chem.AddHs(mol=mol, explicitOnly=False)
        case "implicit":
            mol = Chem.RemoveHs(
                mol=mol,
                implicitOnly=False,
                updateExplicitCount=False,
                sanitize=True,
            )

            for atom in mol.GetAtoms():
                n_implicit_h = atom.GetNumImplicitHs()
                if n_implicit_h:
                    atom.SetNumExplicitHs(atom.GetNumExplicitHs() + n_implicit_h)
                    atom.SetNoImplicit(True)

            mol.UpdatePropertyCache(strict=False)
            return mol
        case _:
            raise ValueError(f"{h=}")


def mol_from_smiles(smiles: str, *, h: str):
    """Parse SMILES and apply one configured hydrogen view."""

    mol = Chem.MolFromSmiles(smiles)
    Require(mol is not None) | ValueError(smiles)

    return mol_with_hydrogen_view(mol, h=h)


def preprocess_mol(
        *,
        graph_mol,
        grimace_mol,
        grimace_flags: Mapping[str, bool],
        grimace_prepared_mol_compression: str,
        skip_mol_normalization: bool = False,
) -> PreprocessedMol:
    """Build graph arrays and GRIMACE bytes from explicit molecule views."""

    with timing.timed("graph.mol_to_graph"):
        graph = mol_to_graph(
            mol=graph_mol,
            dangerously_skip_normalization=skip_mol_normalization,
        )

    with timing.timed("graph.graph_dict_to_pyg_dict"):
        graph = graph_dict_to_pyg_dict(graph)

    with timing.timed("grimace.prepare_mol"):
        prepared_mol = (
            grimace
            .PrepareMol(mol=grimace_mol, **grimace_flags)
            .to_bytes(compression=grimace_prepared_mol_compression)
        )

    return PreprocessedMol(
        graph=graph,
        grimace_prepared_mol=prepared_mol,
        grimace_flags=dict(grimace_flags),
    )


@dataclass(frozen=True, slots=True)
class MoleculePreprocessPolicy:
    """
    Deterministic molecule preprocessing policy shared by datasets and inference.

    The policy owns the two molecule views used downstream:

    - `graph_hydrogen_view` controls graph node rows and atom-cap checks.
    - `grimace_hydrogen_view` controls the molecule passed to GRIMACE.

    Keeping both views here prevents inference and audits from reconstructing a
    subtly different one-row version of the dataset transform.
    """

    atom_caps: GraphAtomCaps
    graph_hydrogen_view: str
    grimace_hydrogen_view: str
    grimace_flags: dict[str, bool]
    grimace_prepared_mol_compression: str

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> MoleculePreprocessPolicy:
        """Build the policy from a resolved `preprocess_mol` config block."""

        return cls(
            atom_caps=GraphAtomCaps(**cfg["atom_caps"]),
            graph_hydrogen_view=cfg["graph_mol"]["hydrogen_view"],
            grimace_hydrogen_view=cfg["grimace_mol"]["hydrogen_view"],
            grimace_flags=dict(cfg["grimace_flags"]),
            grimace_prepared_mol_compression=cfg["prepared_mol_compression"],
        )

    def __post_init__(self) -> None:
        Require(type(self.graph_hydrogen_view) is str) | TypeError(f"{self.graph_hydrogen_view=}")
        Require(type(self.grimace_hydrogen_view) is str) | TypeError(f"{self.grimace_hydrogen_view=}")
        Require(type(self.grimace_prepared_mol_compression) is str) | TypeError(
            f"{self.grimace_prepared_mol_compression=}",
        )

        Require(self.graph_hydrogen_view in { "explicit", "implicit" }) | ValueError(self.graph_hydrogen_view)
        Require(self.grimace_hydrogen_view in { "explicit", "implicit" }) | ValueError(self.grimace_hydrogen_view)
        Require(self.grimace_prepared_mol_compression == "zstd") | ValueError(
            self.grimace_prepared_mol_compression,
        )

    def preprocessed_mol_from_smiles(self, smiles: str) -> PreprocessedMol:
        """
        Parse one SMILES and build the memoizable molecule payload.

        Raises:
            MoleculeAtomCapError: The configured graph molecule view is larger
                than `atom_caps`.
            ValueError: RDKit parsing, graph encoding, or GRIMACE preparation
                rejected the molecule.
        """

        with timing.timed("mol.from_smiles"):
            mol = Chem.MolFromSmiles(smiles)
            Require(mol is not None) | ValueError(smiles)

        graph_mol = mol_with_hydrogen_view(mol, h=self.graph_hydrogen_view)

        # Atom caps are graph caps: they are evaluated on the exact molecule
        # representation that will become graph node rows.
        if not self.atom_caps.accepts(graph_mol):
            raise MoleculeAtomCapError(smiles)

        # Derive both consumer views from the same parsed molecule. Reuse the
        # graph view only when the two configured views are identical.
        grimace_mol = (
            graph_mol
            if self.grimace_hydrogen_view == self.graph_hydrogen_view
            else mol_with_hydrogen_view(mol, h=self.grimace_hydrogen_view)
        )

        return preprocess_mol(
            graph_mol=graph_mol,
            grimace_mol=grimace_mol,
            grimace_flags=self.grimace_flags,
            grimace_prepared_mol_compression=self.grimace_prepared_mol_compression,
            # `graph_mol` already encodes the configured graph view; do not let
            # graph construction apply another H policy.
            skip_mol_normalization=True,
        )


class PreprocessMolTrafo(IterableDataset):
    """Attach memoizable graph arrays and GRIMACE bytes before row caching."""

    def __init__(
            self,
            *,
            atom_caps: Mapping[str, Any],
            graph_mol: Mapping[str, Any],
            grimace_mol: Mapping[str, Any],
            grimace_flags: Mapping[str, bool],
            prepared_mol_compression: str,
            if_mol_error: str,
            warn_error_fraction: float,
    ):
        super().__init__()
        self.policy = MoleculePreprocessPolicy(
            atom_caps=GraphAtomCaps(**atom_caps),
            graph_hydrogen_view=graph_mol["hydrogen_view"],
            grimace_hydrogen_view=grimace_mol["hydrogen_view"],
            grimace_flags=dict(grimace_flags),
            grimace_prepared_mol_compression=prepared_mol_compression,
        )

        Require(type(if_mol_error) is str) | TypeError(f"{if_mol_error=}")
        Require(type(warn_error_fraction) in (int, float)) | TypeError(f"{warn_error_fraction=}")

        self.if_mol_error = if_mol_error
        self.warn_error_fraction = warn_error_fraction
        self._dataset = None
        self.seen_count = 0
        self.emitted_count = 0
        self.skipped_count = 0
        self.cap_dropped_count = 0
        self.mol_error_count = 0

        Require(self.if_mol_error in { "raise", "skip" }) | ValueError(self.if_mol_error)
        Require(0.0 <= self.warn_error_fraction <= 1.0) | ValueError(self.warn_error_fraction)

    def __call__(self, dataset: IterableDataset):
        self._dataset = dataset
        return self

    def __iter__(self):
        log.debug(f"{self.__class__.__name__} start")

        self.seen_count = 0
        self.emitted_count = 0
        self.skipped_count = 0
        self.cap_dropped_count = 0
        self.mol_error_count = 0

        for sample in self._dataset:
            self.seen_count += 1

            try:
                sample.preprocessed_mol = self.policy.preprocessed_mol_from_smiles(sample.smiles)
            except MoleculeAtomCapError:
                self.cap_dropped_count += 1
                self.skipped_count += 1
                continue
            except ValueError as ex:
                match self.if_mol_error:
                    case "skip":
                        log.debug(f"{self.__class__.__name__}: skipping {sample.smiles=} because of {ex=}")
                        self.mol_error_count += 1
                        self.skipped_count += 1
                        continue
                    case "raise":
                        raise
                    case _:
                        raise AssertionError(self.if_mol_error)

            self.emitted_count += 1
            yield sample

        timing.count("mol.samples", self.emitted_count)
        timing.count("mol.skipped", self.skipped_count)
        timing.count("mol.cap_dropped", self.cap_dropped_count)
        timing.count("mol.error_skipped", self.mol_error_count)

        if self.seen_count and (self.mol_error_count > self.warn_error_fraction * self.seen_count):
            mol_error_count = self.mol_error_count
            seen_count = self.seen_count
            skipped_pct = 100.0 * mol_error_count / seen_count

            log.warning(
                f"{self.__class__.__name__}: molecule preprocessing failures "
                f"{mol_error_count=} "
                f"{seen_count=} "
                f"{skipped_pct=:.1f}",
            )

        emitted_count = self.emitted_count
        cap_dropped_count = self.cap_dropped_count
        mol_error_count = self.mol_error_count

        log.debug(
            f"{self.__class__.__name__} done: "
            f"{emitted_count=} "
            f"{cap_dropped_count=} "
            f"{mol_error_count=}",
        )
