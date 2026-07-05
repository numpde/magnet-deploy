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
        self.atom_caps = GraphAtomCaps(**atom_caps)

        graph_hydrogen_view = graph_mol["hydrogen_view"]
        grimace_hydrogen_view = grimace_mol["hydrogen_view"]

        # These are preprocessing policy switches, not user-display strings.
        # Reject coercible values so a typo changes the run loudly instead of
        # becoming an accidental molecule-view setting.
        Require(type(graph_hydrogen_view) is str) | TypeError(f"{graph_hydrogen_view=}")
        Require(type(grimace_hydrogen_view) is str) | TypeError(f"{grimace_hydrogen_view=}")
        Require(type(prepared_mol_compression) is str) | TypeError(f"{prepared_mol_compression=}")
        Require(type(if_mol_error) is str) | TypeError(f"{if_mol_error=}")
        Require(type(warn_error_fraction) in (int, float)) | TypeError(f"{warn_error_fraction=}")

        self.graph_hydrogen_view = graph_hydrogen_view
        self.grimace_hydrogen_view = grimace_hydrogen_view
        self.grimace_flags = dict(grimace_flags)
        self.grimace_prepared_mol_compression = prepared_mol_compression
        self.if_mol_error = if_mol_error
        self.warn_error_fraction = warn_error_fraction
        self._dataset = None
        self.seen_count = 0
        self.emitted_count = 0
        self.skipped_count = 0
        self.cap_dropped_count = 0
        self.mol_error_count = 0

        Require(self.grimace_prepared_mol_compression == "zstd") | ValueError(self.grimace_prepared_mol_compression)
        Require(self.graph_hydrogen_view in { "explicit", "implicit" }) | ValueError(self.graph_hydrogen_view)
        Require(self.grimace_hydrogen_view in { "explicit", "implicit" }) | ValueError(self.grimace_hydrogen_view)
        Require(self.if_mol_error in { "raise", "skip" }) | ValueError(self.if_mol_error)
        Require(0.0 <= self.warn_error_fraction <= 1.0) | ValueError(self.warn_error_fraction)

    @staticmethod
    def mol_from_smiles(smiles: str, *, h: str):
        """Parse SMILES and apply the requested RDKit hydrogen view."""

        mol = Chem.MolFromSmiles(smiles)
        Require(mol is not None) | ValueError(smiles)

        return PreprocessMolTrafo.mol_with_hydrogen_view(mol, h=h)

    @staticmethod
    def mol_with_hydrogen_view(mol, *, h: str):
        """
        Return the requested graph-safe hydrogen view of one molecule.

        This helper is the SSoT for the molecule view used by preprocessing.

        `h` is "explicit" or "implicit".
        """

        mol = Chem.Mol(mol)

        match h:
            case "explicit":
                return Chem.AddHs(mol=mol, explicitOnly=False)
            case "implicit":
                mol = Chem.RemoveHs(mol=mol, implicitOnly=False, updateExplicitCount=False, sanitize=True)

                # The graph feature vocabulary stores small explicit-H counts,
                # not arbitrary RDKit implicit-H counters. Keep the compact
                # heavy-atom row count while making the representation encodable.
                for atom in mol.GetAtoms():
                    n_implicit_h = atom.GetNumImplicitHs()
                    if n_implicit_h:
                        atom.SetNumExplicitHs(atom.GetNumExplicitHs() + n_implicit_h)
                        atom.SetNoImplicit(True)

                mol.UpdatePropertyCache(strict=False)
                return mol
            case _:
                raise ValueError(f"{h=}")

    @staticmethod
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
            graph = mol_to_graph(mol=graph_mol, dangerously_skip_normalization=skip_mol_normalization)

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
                with timing.timed("mol.from_smiles"):
                    mol = Chem.MolFromSmiles(sample.smiles)
                    Require(mol is not None) | ValueError(sample.smiles)

                graph_mol = self.mol_with_hydrogen_view(mol, h=self.graph_hydrogen_view)

                # This is the graph-node cap because `graph_mol` is the same
                # molecule representation passed to `mol_to_graph(...)` below.
                if not self.atom_caps.accepts(graph_mol):
                    self.cap_dropped_count += 1
                    self.skipped_count += 1
                    continue

                # Each consumer owns one hydrogen-view setting. If the settings
                # match, reuse the graph molecule; otherwise derive the second
                # view from the same parsed RDKit molecule.
                grimace_mol = (
                    graph_mol
                    if self.grimace_hydrogen_view == self.graph_hydrogen_view
                    else self.mol_with_hydrogen_view(mol, h=self.grimace_hydrogen_view)
                )

                preprocessed_mol = self.preprocess_mol(
                    graph_mol=graph_mol,
                    grimace_mol=grimace_mol,
                    grimace_flags=self.grimace_flags,
                    grimace_prepared_mol_compression=self.grimace_prepared_mol_compression,
                    # `graph_mol` already encodes the configured graph view;
                    # do not let graph construction apply another H policy.
                    skip_mol_normalization=True,
                )

                sample.preprocessed_mol = preprocessed_mol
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
