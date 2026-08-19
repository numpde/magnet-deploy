"""Deterministic molecule preprocessing before memoization."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
from rdkit import Chem
from torch.utils.data import IterableDataset

from magnet import log
from magnet.mol.mol_and_smiles import normalize_mol
from magnet.mol.mol_graph_data import mol_to_graph
from magnet.stairway.e_02_ch_nmrexp.data.molecule_graph import (
    UnsupportedE02GraphError,
    graph_dict_to_e02_payload,
)
from magnet.utils import timing
from magnet.utils.misc import Require


@dataclass(frozen=True, slots=True)
class PreprocessedMol:
    """Memoizable molecule payload shared by graph collation and GRIMACE."""

    graph: dict[str, np.ndarray]
    grimace_prepared_mol: bytes


class GraphNodeCapacityError(ValueError):
    """Raised when the projected graph has more nodes than the model can represent."""


class InvalidSourceMoleculeError(ValueError):
    """RDKit could not parse a source SMILES into a molecule."""


class MoleculeNormalizationError(ValueError):
    """Normalization could not preserve the parsed molecule's registered identity."""


class MissingPreparedMolError(RuntimeError):
    """An admitted molecule has no payload in the required PreparedMol artifact."""


def graph_mol_from_normalized(normalized_mol, *, add_ordinary_hydrogens: bool):
    """Return an independent hydrogen projection of an already-normalized molecule.

    Copying at this boundary lets callers derive both hydrogen views from one
    normalization without either RDKit transformation affecting the other.
    """

    normalized_mol = Chem.Mol(normalized_mol)
    if add_ordinary_hydrogens:
        return Chem.AddHs(normalized_mol, explicitOnly=False)

    return Chem.RemoveHs(
        normalized_mol,
        implicitOnly=False,
        updateExplicitCount=False,
        sanitize=True,
    )


def normalize_source_mol(source_mol):
    """Normalize a parsed source molecule or report an identity-changing round trip."""

    try:
        return normalize_mol(source_mol)
    except AssertionError as error:
        raise MoleculeNormalizationError(
            "Molecule normalization changed the parsed molecule's registered identity.",
        ) from error


def graph_mol_from_source(mol, *, add_ordinary_hydrogens: bool):
    """Normalize chemical identity, then select the encoder's hydrogen view."""

    return graph_mol_from_normalized(
        normalize_source_mol(mol),
        add_ordinary_hydrogens=add_ordinary_hydrogens,
    )


def source_mol_from_smiles(smiles: str):
    """Parse one source molecule without applying an encoder projection."""

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        raise InvalidSourceMoleculeError(f"RDKit could not parse source SMILES {smiles!r}.")

    return mol


def build_preprocessed_mol(
        *,
        graph_mol,
        prepared: bytes,
) -> PreprocessedMol:
    """Build the projected graph and attach its verified GRIMACE payload."""

    with timing.timed("graph.mol_to_graph"):
        graph = mol_to_graph(mol=graph_mol, dangerously_skip_normalization=True)

    with timing.timed("graph.graph_dict_to_e02_payload"):
        graph = graph_dict_to_e02_payload(graph)

    Require(isinstance(prepared, bytes)) | TypeError(f"{type(prepared)=}")

    return PreprocessedMol(
        graph=graph,
        grimace_prepared_mol=prepared,
    )


class PreprocessMolTrafo(IterableDataset):
    """Attach memoizable graph arrays and GRIMACE bytes before row caching."""

    def __init__(
            self,
            *,
            graph_node_capacity: int,
            graph_input: Mapping[str, Any],
            if_mol_error: str,
            warn_error_fraction: float,
    ):
        super().__init__()
        add_ordinary_hydrogens = graph_input["add_ordinary_hydrogens"]

        Require(type(graph_node_capacity) is int) | TypeError(f"{graph_node_capacity=}")
        Require(graph_node_capacity >= 1) | ValueError(f"{graph_node_capacity=}")
        Require(type(add_ordinary_hydrogens) is bool) | TypeError(
            f"{add_ordinary_hydrogens=}",
        )
        Require(type(warn_error_fraction) in (int, float)) | TypeError(f"{warn_error_fraction=}")

        self.graph_node_capacity = graph_node_capacity
        self.add_ordinary_hydrogens = add_ordinary_hydrogens
        self.if_mol_error = if_mol_error
        self.warn_error_fraction = warn_error_fraction
        self._dataset = None
        self.seen_count = 0
        self.emitted_count = 0
        self.cap_dropped_count = 0
        self.mol_error_count = 0

        Require(self.if_mol_error in { "raise", "skip" }) | ValueError(self.if_mol_error)
        Require(0.0 <= self.warn_error_fraction <= 1.0) | ValueError(self.warn_error_fraction)

    def _preprocessed_mol_from_smiles(
            self,
            smiles: str,
            *,
            prepared: bytes | None,
    ) -> PreprocessedMol:
        """Build the graph view and independent GRIMACE target for one source molecule."""

        with timing.timed("mol.from_smiles"):
            source_mol = source_mol_from_smiles(smiles)

        graph_mol = graph_mol_from_source(
            source_mol,
            add_ordinary_hydrogens=self.add_ordinary_hydrogens,
        )

        # Reject before memoization on the exact atoms that become graph nodes.
        if graph_mol.GetNumAtoms() > self.graph_node_capacity:
            raise GraphNodeCapacityError(smiles)

        if prepared is None:
            raise MissingPreparedMolError(
                f"PreparedMol artifact has no payload for admitted molecule {smiles!r}.",
            )

        return build_preprocessed_mol(
            graph_mol=graph_mol,
            prepared=prepared,
        )

    def __call__(self, dataset: IterableDataset):
        self._dataset = dataset
        return self

    def __iter__(self):
        log.debug(f"{self.__class__.__name__} start")

        self.seen_count = 0
        self.emitted_count = 0
        self.cap_dropped_count = 0
        self.mol_error_count = 0

        for sample in self._dataset:
            self.seen_count += 1
            prepared = sample.prepared
            try:
                sample.preprocessed_mol = self._preprocessed_mol_from_smiles(
                    sample.smiles,
                    prepared=prepared,
                )
            except GraphNodeCapacityError:
                self.cap_dropped_count += 1
                continue
            except (
                    InvalidSourceMoleculeError,
                    MoleculeNormalizationError,
                    UnsupportedE02GraphError,
            ) as ex:
                if self.if_mol_error == "raise":
                    raise

                log.debug(f"{self.__class__.__name__}: skipping {sample.smiles=} because of {ex=}")
                self.mol_error_count += 1
                continue

            self.emitted_count += 1
            yield sample

        timing.count("mol.samples", self.emitted_count)
        timing.count("mol.skipped", self.cap_dropped_count + self.mol_error_count)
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

        cap_dropped_pct = (
            100.0 * self.cap_dropped_count / self.seen_count
            if self.seen_count
            else 0.0
        )
        log.info(
            f"{self.__class__.__name__}: graph-row capacity drops "
            f"cap_dropped_count={self.cap_dropped_count} "
            f"seen_count={self.seen_count} "
            f"cap_dropped_pct={cap_dropped_pct:.3f}",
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
