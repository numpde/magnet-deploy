"""Prepare eligible NMRExp entries before source-spectrum selection.

Provenance: projects the shared NMRExp entry schema into typed source targets.
Adaptation: preserves one entry's unassigned peak intervals, sorted padded
H J array, multiplicity IDs, solvent ID, and source index for later selection.
The prepared source's J width also owns the model value/count head dimensions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np


# The prepared NMRExp schema pads each peak's reported J list to eight columns.
J_SLOTS = 8


@dataclass(frozen=True, slots=True)
class SpectrumTarget:
    """One NMRExp entry's unassigned peak groups and source metadata."""

    source_entry_index: int
    nuc_id: int
    solvent_id: int
    shift_lo: np.ndarray
    shift_hi: np.ndarray
    integrals: np.ndarray | None
    j_vals: np.ndarray | None = None
    mult_ids: np.ndarray | None = None

    @property
    def shifts(self) -> np.ndarray:
        return (self.shift_lo + self.shift_hi) / 2


def target_from_entry(
        raw: Mapping[str, Any],
        *,
        source_entry_index: int,
        h_source_id: int,
        c_source_id: int,
        known_solvent_ids: set[int],
) -> tuple[SpectrumTarget | None, str | None]:
    """Return a locally valid entry or one exclusion reason before graph gates.

    Local checks cover nucleus, solvent, shift intervals, and H numeric fields.
    """

    nuc_ids = np.asarray(raw["nuc_ids"], dtype=np.uint8)
    if (nuc_ids.size == 0) or not np.all(nuc_ids == nuc_ids[0]):
        return None, "nucleus"
    nuc_id = int(nuc_ids[0])
    if nuc_id not in (h_source_id, c_source_id):
        return None, "nucleus"
    solvent_id = int(raw["nmr_solvent_id"])
    if solvent_id not in known_solvent_ids:
        return None, "solvent"

    lo = np.asarray(raw["shift_lo"], dtype=np.float32)
    hi = np.asarray(raw["shift_hi"], dtype=np.float32)
    if (lo.shape != hi.shape) or (lo.shape != (int(raw["peak_count"]),)):
        raise ValueError(f"target_from_entry: {source_entry_index=} {lo.shape=} {hi.shape=}")
    if not (np.isfinite(lo).all() and np.isfinite(hi).all() and (lo <= hi).all()):
        return None, "shift"

    integrals = j_vals = mult_ids = None
    if nuc_id == h_source_id:
        integrals = np.asarray(raw["integ"], dtype=np.float32)
        if integrals.shape != lo.shape:
            raise ValueError(f"target_from_entry: {source_entry_index=} {integrals.shape=}")
        if not (np.isfinite(integrals).all() and (integrals > 0).all()):
            return None, "integral"
        j_vals = np.asarray(raw["j_vals"], dtype=np.float32)
        mult_ids = np.asarray(raw["mult_ids"], dtype=np.int64)
        if (j_vals.shape != (len(lo), J_SLOTS)) or (mult_ids.shape != lo.shape):
            raise ValueError(f"target_from_entry: {source_entry_index=} {j_vals.shape=} {mult_ids.shape=}")
        if not (np.isfinite(j_vals).all() and (j_vals >= 0).all()):
            return None, "j_vals"

    return SpectrumTarget(
        source_entry_index=source_entry_index,
        nuc_id=nuc_id,
        solvent_id=solvent_id,
        shift_lo=lo,
        shift_hi=hi,
        integrals=integrals,
        j_vals=j_vals,
        mult_ids=mult_ids,
    ), None
