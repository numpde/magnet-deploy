"""Select one eligible source entry per available nucleus and epoch.

Provenance: adapts E02's deterministic select_nmr_source_entries transform
and SelectNmrSourceEntriesTrafo's data-selection epoch_offset.
Adaptation: retains the prepared graph while choosing one H and/or C entry
by the existing hash policy; training uses runtime epoch plus offset so a
continuation can advance source views without changing Trainer epochs.
Validation keeps the existing fixed epoch-zero policy.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from torch.utils.data import IterableDataset

from magnet.stairway.g_01_nmr_forward.data.selection import select_spectrum_targets
from magnet.stairway.g_01_nmr_forward.data.selection_epoch import SelectionEpoch
from magnet.stairway.g_01_nmr_forward.data.targets import SpectrumTarget
from magnet.utils.misc import Require


@dataclass(frozen=True, slots=True)
class ForwardSample:
    smiles: str
    graph: dict[str, np.ndarray]
    targets: tuple[SpectrumTarget, ...]


class SelectSpectrumSource(IterableDataset):
    """Select source views without mutating cached candidates.

    Training adds the offset to the runtime epoch. Without a runtime clock,
    selection uses view zero and requires zero offset.
    """

    def __init__(
            self, *, source_nuc_ids: tuple[int, ...],
            seed: int, selection_epoch: SelectionEpoch | None,
            epoch_offset: int = 0,
    ) -> None:
        super().__init__()
        Require(type(epoch_offset) is int) | TypeError(f"SelectSpectrumSource: {epoch_offset=}")
        Require(epoch_offset >= 0) | ValueError(f"SelectSpectrumSource: {epoch_offset=} < 0")
        Require((selection_epoch is not None) or (epoch_offset == 0)) | ValueError(
            f"SelectSpectrumSource: {epoch_offset=} requires a runtime selection epoch",
        )
        self.source = None
        self.source_nuc_ids = source_nuc_ids
        self.seed = seed
        self.selection_epoch = selection_epoch
        self.epoch_offset = epoch_offset

    def __call__(self, source: IterableDataset):
        self.source = source
        return self

    def __iter__(self):
        epoch = (
            self.epoch_offset + self.selection_epoch.get()
            if self.selection_epoch is not None else 0
        )

        for sample in self.source:
            selected = select_spectrum_targets(
                sample.by_nucleus,
                source_nuc_ids=self.source_nuc_ids,
                seed=self.seed,
                epoch=epoch,
                molecule_identity=sample.smiles,
            )
            yield ForwardSample(smiles=sample.smiles, graph=sample.graph, targets=selected)
