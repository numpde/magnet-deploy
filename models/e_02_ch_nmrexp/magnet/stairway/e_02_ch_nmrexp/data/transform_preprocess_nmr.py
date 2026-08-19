"""
Deterministic NMR preprocessing that is safe to place before memoization.

This module turns raw per-spectrum fields into grouped, typed NumPy payloads for
downstream source-entry selection and batch layout.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from torch.utils.data import IterableDataset

from magnet import PATHS, log
from magnet.stairway.e_02_ch_nmrexp.data.dataset import NmrEntry
from magnet.stairway.e_02_ch_nmrexp.data.nmr_schema import (
    NMR_FEATURE_NAMES,
    NMR_ID_DTYPE,
    NMR_SHIFT_DTYPE,
    NMR_STATUS_ABSENT,
    NMR_STATUS_DTYPE,
    NMR_STATUS_INVALID,
    NMR_STATUS_MISSING,
    NMR_STATUS_OBSERVED,
    NMR_VALUE_DTYPE,
)
from magnet.stairway.e_02_ch_nmrexp.data.nmr_selection import load_nucleus_label_to_id
from magnet.utils import timing
from magnet.utils.files import resolve_path


@dataclass(frozen=True, slots=True)
class PreprocessedNmrEntry:
    """One spectrum after deterministic casting, reshaping, and quality scans."""

    source_entry_index: int
    nuc_id: int
    peak_count: int
    features: dict[str, np.ndarray]


@dataclass(frozen=True, slots=True)
class PreprocessedNmr:
    """All spectra for one molecule, grouped by nucleus id for later selection."""

    entries_by_nuc_id: dict[int, tuple[PreprocessedNmrEntry, ...]]


@dataclass(frozen=True, slots=True)
class NucleusMeasurementLimits:
    """Plausibility limits that classify recorded values without deleting peaks."""

    shift: tuple[float, float]
    max_shift_width: float
    mhz: tuple[float, float]
    max_j: float


def _status(*, missing: np.ndarray, invalid: np.ndarray) -> np.ndarray:
    status = np.full(missing.shape, NMR_STATUS_OBSERVED, dtype=NMR_STATUS_DTYPE)
    status[missing] = NMR_STATUS_MISSING
    status[invalid & ~missing] = NMR_STATUS_INVALID
    return status


def preprocess_nmr_entries(
        entries: tuple[NmrEntry, ...],
        *,
        limits_by_nuc_id: dict[int, NucleusMeasurementLimits],
) -> PreprocessedNmr:
    """
    Convert raw NMR entries into memoizable, collator-ready spectra.

    Every reported peak survives. Numeric measurements are classified as
    observed, missing, invalid, or absent for the model's tagged input paths.
    """

    preprocessed = tuple(_preprocess_entry(entry, limits_by_nuc_id=limits_by_nuc_id) for entry in entries)
    entries_by_nuc_id: dict[int, list[PreprocessedNmrEntry]] = { }

    for entry in preprocessed:
        entries_by_nuc_id.setdefault(entry.nuc_id, []).append(entry)

    return PreprocessedNmr(
        entries_by_nuc_id={
            nuc_id: tuple(nuc_entries)
            for (nuc_id, nuc_entries) in entries_by_nuc_id.items()
        },
    )


def _validate_features(features: dict[str, np.ndarray], *, peak_count: int) -> None:
    assert tuple(features) == NMR_FEATURE_NAMES

    for (name, value) in features.items():
        assert value.shape[0] == peak_count, (name, value.shape, peak_count)


def _preprocess_entry(
        entry: NmrEntry,
        *,
        limits_by_nuc_id: dict[int, NucleusMeasurementLimits],
) -> PreprocessedNmrEntry:
    peak_count = int(entry.peak_count)

    peak_values = {
        "shift_lo": np.asarray(entry.shift_lo, dtype=NMR_SHIFT_DTYPE),
        "shift_hi": np.asarray(entry.shift_hi, dtype=NMR_SHIFT_DTYPE),
        "integral": np.asarray(entry.integ, dtype=NMR_VALUE_DTYPE),
        "j_vals": np.asarray(entry.j_vals, dtype=NMR_VALUE_DTYPE),
    }
    peak_ids = {
        "mult_ids": np.asarray(entry.mult_ids, dtype=NMR_ID_DTYPE),
        "nuc_ids": np.asarray(entry.nuc_ids, dtype=NMR_ID_DTYPE),
    }

    shift_lo = peak_values["shift_lo"]
    shift_hi = peak_values["shift_hi"]
    integral = peak_values["integral"]
    j_vals = peak_values["j_vals"]
    mult_ids = peak_ids["mult_ids"]
    nuc_ids = peak_ids["nuc_ids"]

    assert shift_lo.shape == (peak_count,)
    assert shift_hi.shape == (peak_count,)
    assert integral.shape == (peak_count,)
    assert j_vals.shape[0] == peak_count
    assert mult_ids.shape == (peak_count,)
    assert nuc_ids.shape == (peak_count,)
    assert np.all(nuc_ids == nuc_ids[0]), nuc_ids

    nuc_id = int(nuc_ids[0])
    limits = limits_by_nuc_id.get(nuc_id)

    shift_missing = np.isnan(shift_lo) | np.isnan(shift_hi)
    shift_invalid = ~np.isfinite(shift_lo) | ~np.isfinite(shift_hi) | (shift_lo > shift_hi)
    if limits is not None:
        shift_invalid |= (
            (shift_lo < limits.shift[0])
            | (shift_hi > limits.shift[1])
            | ((shift_hi - shift_lo) > limits.max_shift_width)
        )
    shift_status = _status(missing=shift_missing, invalid=shift_invalid)

    integral_missing = np.isnan(integral)
    integral_status = _status(
        missing=integral_missing,
        invalid=~np.isfinite(integral),
    )

    j_missing = np.isnan(j_vals)
    j_invalid = ~np.isfinite(j_vals)
    if limits is not None:
        j_invalid |= np.abs(j_vals) > limits.max_j
    j_status = _status(missing=j_missing, invalid=j_invalid)
    j_status[(j_vals == 0) & ~j_missing] = NMR_STATUS_ABSENT

    nmr_frequency_mhz = float(entry.nmr_frequency_mhz)
    mhz_missing = np.isnan(nmr_frequency_mhz)
    mhz_invalid = not np.isfinite(nmr_frequency_mhz)
    if limits is not None:
        mhz_invalid |= not (limits.mhz[0] <= nmr_frequency_mhz <= limits.mhz[1])
    mhz_status = _status(
        missing=np.full(peak_count, mhz_missing),
        invalid=np.full(peak_count, mhz_invalid),
    )
    spectrum_values = {
        "mhz": np.full((peak_count, 1), nmr_frequency_mhz, dtype=NMR_VALUE_DTYPE),
    }
    spectrum_ids = {
        "solvent_ids": np.full((peak_count,), int(entry.nmr_solvent_id), dtype=NMR_ID_DTYPE),
    }
    features = {
        "shift_lo": shift_lo[:, None],
        "shift_hi": shift_hi[:, None],
        "integral": integral[:, None],
        "j_vals": j_vals,
        "shift_status": shift_status,
        "integral_status": integral_status,
        "j_status": j_status,
        "mhz_status": mhz_status,
        "mult_ids": mult_ids,
        "nuc_ids": nuc_ids,
        "mhz": spectrum_values["mhz"],
        "solvent_ids": spectrum_ids["solvent_ids"],
    }
    _validate_features(features, peak_count=peak_count)

    return PreprocessedNmrEntry(
        source_entry_index=entry.source_entry_index,
        nuc_id=nuc_id,
        peak_count=peak_count,
        features=features,
    )


class PreprocessNmrTrafo(IterableDataset):
    """Attach deterministic NMR payloads that are safe to cache per worker."""

    def __init__(self, *, measurement_limits: dict):
        super().__init__()
        nuc_vocab_path = Path(resolve_path(measurement_limits["nuc_vocab_path"], base=PATHS.DATASETS))
        label_to_id = load_nucleus_label_to_id(nuc_vocab_path)
        self.limits_by_nuc_id = {
            label_to_id[str(label)]: NucleusMeasurementLimits(
                shift=tuple(float(value) for value in values["shift"]),
                max_shift_width=float(values["max_shift_width"]),
                mhz=tuple(float(value) for value in values["mhz"]),
                max_j=float(values["max_j"]),
            )
            for (label, values) in measurement_limits["by_label"].items()
        }
        self._dataset = None

    def __call__(self, dataset: IterableDataset):
        self._dataset = dataset
        return self

    def __iter__(self):
        log.debug(f"{self.__class__.__name__} start")

        n_samples = 0

        for sample in self._dataset:
            with timing.timed("nmr.preprocess"):
                sample.preprocessed_nmr = preprocess_nmr_entries(
                    sample.entries,
                    limits_by_nuc_id=self.limits_by_nuc_id,
                )
            n_samples += 1
            yield sample

        timing.count("nmr.samples", n_samples)
        log.debug(f"{self.__class__.__name__} done: {n_samples=}")
