"""
Deterministic NMR preprocessing that is safe to place before memoization.

This module turns raw per-spectrum fields into grouped, typed NumPy payloads so
the collator can focus on stochastic spectrum selection and batch layout.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from torch.utils.data import IterableDataset

from magnet import log
from magnet.stairway.e_01_jvae_nmrexp.data.dataset import NmrEntry
from magnet.utils import timing
from magnet.utils.misc import Require


NMR_VALUE_DTYPE = np.float16
NMR_ID_DTYPE = np.int32

# Single source of truth for feature names and NumPy dtypes consumed by the NMR
# collator. Keep feature grouping here so tests can assert the contract once.
NMR_PEAK_VALUE_FEATURES = (
    "shift_lo",
    "shift_hi",
    "integral",
    "j_vals",
)
NMR_PEAK_ID_FEATURES = (
    "mult_ids",
    "nuc_ids",
)
NMR_SPECTRUM_VALUE_FEATURES = (
    "mhz",
)
NMR_SPECTRUM_ID_FEATURES = (
    "solvent_ids",
)
NMR_FEATURE_NAMES = (
    *NMR_PEAK_VALUE_FEATURES,
    *NMR_PEAK_ID_FEATURES,
    *NMR_SPECTRUM_VALUE_FEATURES,
    *NMR_SPECTRUM_ID_FEATURES,
)

SPECTRUM_FILTER_KEEP = "keep"
SPECTRUM_FILTER_DROP = "drop"
SPECTRUM_FILTER_POLICIES = (SPECTRUM_FILTER_KEEP, SPECTRUM_FILTER_DROP)


@dataclass(frozen=True, slots=True)
class PreprocessedNmrEntry:
    """One spectrum after deterministic casting, reshaping, and quality scans."""

    nuc_id: int
    peak_count: int
    has_missing_shift: bool
    has_missing_mhz: bool
    n_missing_integral: int
    features: dict[str, np.ndarray]


@dataclass(frozen=True, slots=True)
class PreprocessedNmr:
    """All spectra for one molecule, grouped by nucleus id for later selection."""

    entries: tuple[PreprocessedNmrEntry, ...]
    entries_by_nuc_id: dict[int, tuple[PreprocessedNmrEntry, ...]]


@dataclass(frozen=True, slots=True)
class SpectrumFilter:
    """Source-level spectrum filter applied before stochastic spectrum selection."""

    if_missing_mhz: str
    if_missing_shift: str
    if_missing_integral: str

    def __post_init__(self) -> None:
        for name in ("if_missing_mhz", "if_missing_shift", "if_missing_integral"):
            value = getattr(self, name)
            Require(value in SPECTRUM_FILTER_POLICIES) | ValueError(f"{name}={value!r}")


def _keep_spectrum(entry: PreprocessedNmrEntry, *, spectrum_filter: SpectrumFilter) -> bool:
    if entry.has_missing_mhz and spectrum_filter.if_missing_mhz == SPECTRUM_FILTER_DROP:
        return False

    if entry.has_missing_shift and spectrum_filter.if_missing_shift == SPECTRUM_FILTER_DROP:
        return False

    if entry.n_missing_integral and spectrum_filter.if_missing_integral == SPECTRUM_FILTER_DROP:
        return False

    return True


def preprocess_nmr_entries(entries: tuple[NmrEntry, ...], *, spectrum_filter: SpectrumFilter) -> PreprocessedNmr:
    """
    Convert raw NMR entries into memoizable, collator-ready spectra.

    Filtering here is source-level and removes individual spectra before the
    collator's stochastic spectrum selection. It never drops the molecule row.
    """

    preprocessed = tuple(
        entry
        for entry in (_preprocess_entry(entry) for entry in entries)
        if _keep_spectrum(entry, spectrum_filter=spectrum_filter)
    )
    entries_by_nuc_id: dict[int, list[PreprocessedNmrEntry]] = { }

    for entry in preprocessed:
        entries_by_nuc_id.setdefault(entry.nuc_id, []).append(entry)

    return PreprocessedNmr(
        entries=preprocessed,
        entries_by_nuc_id={
            nuc_id: tuple(nuc_entries)
            for (nuc_id, nuc_entries) in entries_by_nuc_id.items()
        },
    )


def _validate_features(features: dict[str, np.ndarray], *, peak_count: int) -> None:
    assert tuple(features) == NMR_FEATURE_NAMES

    for (name, value) in features.items():
        assert value.shape[0] == peak_count, (name, value.shape, peak_count)


def _preprocess_entry(entry: NmrEntry) -> PreprocessedNmrEntry:
    peak_count = int(entry.peak_count)

    peak_values = {
        "shift_lo": np.asarray(entry.shift_lo, dtype=NMR_VALUE_DTYPE),
        "shift_hi": np.asarray(entry.shift_hi, dtype=NMR_VALUE_DTYPE),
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

    nmr_frequency_mhz = float(entry.nmr_frequency_mhz)
    has_missing_mhz = bool(np.isnan(nmr_frequency_mhz))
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
        "mult_ids": mult_ids,
        "nuc_ids": nuc_ids,
        "mhz": spectrum_values["mhz"],
        "solvent_ids": spectrum_ids["solvent_ids"],
    }
    _validate_features(features, peak_count=peak_count)

    return PreprocessedNmrEntry(
        nuc_id=int(nuc_ids[0]),
        peak_count=peak_count,
        has_missing_shift=bool(np.isnan(shift_lo).any() or np.isnan(shift_hi).any()),
        has_missing_mhz=has_missing_mhz,
        n_missing_integral=int(np.isnan(integral).sum(initial=0)),
        features=features,
    )


class PreprocessNmrTrafo(IterableDataset):
    """Attach deterministic NMR payloads that are safe to cache per worker."""

    def __init__(self, *, spectrum_filter: dict):
        super().__init__()
        self.spectrum_filter = SpectrumFilter(**spectrum_filter)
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
                    spectrum_filter=self.spectrum_filter,
                )
            n_samples += 1
            yield sample

        timing.count("nmr.samples", n_samples)
        log.debug(f"{self.__class__.__name__} done: {n_samples=}")
