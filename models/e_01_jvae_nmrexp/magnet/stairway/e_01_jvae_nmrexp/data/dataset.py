"""Streaming NMRExp source dataset for the e01 JVAE pipeline."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from typing import TYPE_CHECKING

import numpy as np
import numpy.typing as npt
import polars as pl
from omegaconf import DictConfig
from torch.utils.data import IterableDataset, get_worker_info

from magnet import PATHS, log
from magnet.datasets_read._lazy_dataset import apply_hash_selection, shard_for_current_worker
from magnet.datasets_read.nmrexp import NMRExpDataset
from magnet.stairway.e_01_jvae_nmrexp.data.diagnostics import E01DatasetDiagnosticsMixin
from magnet.utils import timing
from magnet.utils.files import resolve_path
from magnet.utils.misc import Require

if TYPE_CHECKING:
    from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_mol import PreprocessedMol
    from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_nmr import PreprocessedNmr


NMR_J_SLOTS = 8


@dataclass(frozen=True, slots=True)
class NmrEntry:
    """One raw spectrum entry with peak fields materialized as compact arrays."""

    nmr_frequency_mhz: np.float16
    nmr_solvent_id: np.uint16
    peak_count: np.uint16

    shift_lo: npt.NDArray[np.float16]
    shift_hi: npt.NDArray[np.float16]
    integ: npt.NDArray[np.float16]
    j_vals: npt.NDArray[np.float16]  # shape: (peak_count, NMR_J_SLOTS)
    mult_ids: npt.NDArray[np.uint16]
    nuc_ids: npt.NDArray[np.uint8]

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> NmrEntry:
        """Parse one Polars-materialized entry dict."""

        peak_count = np.uint16(raw["peak_count"])
        n = int(peak_count)

        j_vals = cast(
            npt.NDArray[np.float16],
            np.asarray(raw["j_vals"], dtype=np.float16).reshape((n, NMR_J_SLOTS)),
        )

        out = cls(
            nmr_frequency_mhz=np.float16(raw["nmr_frequency_mhz"]),
            nmr_solvent_id=np.uint16(raw["nmr_solvent_id"]),
            peak_count=peak_count,

            shift_lo=np.asarray(raw["shift_lo"], dtype=np.float16),
            shift_hi=np.asarray(raw["shift_hi"], dtype=np.float16),
            integ=np.asarray(raw["integ"], dtype=np.float16),
            j_vals=j_vals,
            mult_ids=np.asarray(raw["mult_ids"], dtype=np.uint16),
            nuc_ids=np.asarray(raw["nuc_ids"], dtype=np.uint8),
        )

        # Cheap semantic check: all peak-level arrays describe the same peaks.
        for name in ("shift_lo", "shift_hi", "integ", "mult_ids", "nuc_ids"):
            if getattr(out, name).shape != (n,):
                raise ValueError(f"{name} has shape {getattr(out, name).shape}, expected {(n,)}")

        return out


@dataclass
class E01Row:
    """One public sample row as it moves through dataset transforms."""

    smiles: str
    entries: tuple[NmrEntry, ...]
    grimace: dict[str, npt.NDArray] | None
    preprocessed_nmr: PreprocessedNmr | None = None
    preprocessed_mol: PreprocessedMol | None = None
    length: int | None = None

    @classmethod
    def of(cls, *, smiles: Any, entries: Any, grimace: dict[str, npt.NDArray] | None = None) -> E01Row:
        """Parse the Polars row payload into the public transform row object."""

        return cls(
            smiles=str(smiles),
            entries=tuple(NmrEntry.of(entry) for entry in entries),
            grimace=grimace,
        )

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class E01JvaeNmrexpDataset(E01DatasetDiagnosticsMixin, IterableDataset):
    """
    Stream selected NMRExp rows.

    This dataset owns deterministic row selection and table alignment only. It
    deliberately does not build stochastic GRIMACE input; keep that in a
    downstream transform/collator so the lazy Polars plan stays deterministic,
    inspectable, and cheap to validate.
    """

    def __init__(
            self,
            *,
            cfg: DictConfig,
            phase: str,
    ) -> None:
        super().__init__()

        self.cfg = cfg
        self.cfg_source = self.cfg.source
        self.cfg_polars = self.cfg.polars
        self.phase = phase
        self.cfg_view = self.cfg.views[self.phase]

        # These are Polars collection settings, not ML batch settings.
        # A chunk is just the space-bounded materialization boundary between
        # LazyFrame and Python sample iteration.
        Require(type(self.cfg_polars.read_chunk_size) is int) | TypeError
        Require(self.cfg_polars.read_chunk_size >= 1) | ValueError
        Require(type(self.cfg_polars.collect_engine) is str) | TypeError
        Require(type(self.cfg_polars.collect_maintain_order) is bool) | TypeError
        Require(type(self.cfg_polars.streaming_chunk_size) is int) | TypeError
        Require(self.cfg_polars.streaming_chunk_size >= 1) | ValueError
        Require(type(self.cfg_source.nmrexp.rows.dst_field) is str) | TypeError

        self.cfg_read_chunk_size = self.cfg_polars.read_chunk_size
        self.cfg_collect_engine = self.cfg_polars.collect_engine
        self.cfg_collect_maintain_order = self.cfg_polars.collect_maintain_order
        self.cfg_streaming_chunk_size = self.cfg_polars.streaming_chunk_size
        self.cfg_diagnostics = self.cfg_polars.diagnostics

        self.nmrexp_field = self.cfg_source.nmrexp.rows.dst_field

        self.nmrexp = NMRExpDataset(
            **{
                **self.cfg_source.nmrexp.init,
                "path": self._dataset_path(self.cfg_source.nmrexp.init.path),
            },
        )

        phase = self.phase
        source = self.cfg_source.nmrexp.init.path
        read_chunk_size = self.cfg_read_chunk_size
        streaming_chunk_size = self.cfg_streaming_chunk_size
        collect_engine = self.cfg_collect_engine
        log.info(
            f"{self.__class__.__name__} init: "
            f"{phase=} "
            f"{source=} "
            f"{read_chunk_size=} "
            f"{streaming_chunk_size=} "
            f"{collect_engine=}",
        )

    @staticmethod
    def _dataset_path(path: str | Path) -> Path:
        """Resolve paths relative to the project dataset root."""

        return Path(resolve_path(path, base=PATHS.DATASETS))

    def _selected_rows(self, *, for_current_worker: bool = False) -> pl.LazyFrame:
        """
        Build the selected source row plan.

        The order is intentional:

        1. read NMRExp rows lazily as source rows;
        2. apply the phase split / partition;
        3. apply deterministic subsampling inside that phase;
        4. optionally shard the selected rows for the current DataLoader worker.
        """

        rows = self.nmrexp.lazy_source_rows(**self.cfg_source.nmrexp.rows)

        rows = apply_hash_selection(rows, partition=self.cfg_view.partition, subsample=self.cfg_view.subsample)

        if for_current_worker:
            rows = shard_for_current_worker(rows)

        return rows

    def _rows_from_chunk(self, chunk: pl.DataFrame) -> Iterator[E01Row]:
        """
        Yield public row objects from a collected Polars chunk.

        This is the Polars-to-Python boundary. The chunk's column payloads are
        converted only as far as `E01Row`/`NmrEntry`; deterministic enrichment
        and stochastic sampling belong to downstream dataset transforms.
        """

        column_names = tuple(chunk.columns)
        column_values = tuple(chunk.get_column(name) for name in column_names)

        for values in zip(*column_values, strict=True):
            row = dict(zip(column_names, values, strict=True))

            yield E01Row.of(**row)

    def _lazy_projection(self, *, for_current_worker: bool = False) -> pl.LazyFrame:
        """
        Return the minimal lazy table consumed by Python transforms.

        The projection intentionally keeps only molecule identity and NMR
        entries. GRIMACE decoding, NMR preprocessing, and memoization all happen
        after row sharding in DataLoader workers.
        """
        rows = self._selected_rows(for_current_worker=for_current_worker)

        return rows.select(
            "smiles",
            pl.col(self.nmrexp_field).struct.field("entries").alias("entries"),
        )

    def __iter__(self) -> Iterator[E01Row]:
        """
        Stream the lazy plan as Polars chunks, then yield Python samples.
        """

        worker = get_worker_info()
        phase = self.phase
        maintain_order = self.cfg_collect_maintain_order
        worker_label = "main" if worker is None else f"{worker.id}/{worker.num_workers}"

        log.debug(
            f"{self.__class__.__name__} iter: "
            f"{phase=} "
            f"{worker_label=} "
            f"{maintain_order=}",
        )

        rows = self._lazy_projection(for_current_worker=True)
        pl.Config.set_streaming_chunk_size(self.cfg_streaming_chunk_size)
        started_at = self._diagnostics_iter_start(rows)

        log.debug(f"{self.__class__.__name__} lazy plan ready: {phase=}, {worker_label=}")

        batches = rows.collect_batches(
            chunk_size=self.cfg_read_chunk_size,
            maintain_order=self.cfg_collect_maintain_order,
            engine=self.cfg_collect_engine,
        )
        self._diagnostics_after_collect_batches_call(started_at=started_at)

        log.debug(f"{self.__class__.__name__} collect_batches opened: {phase=}, {worker_label=}")

        n_chunks = 0
        emitted_rows = 0

        chunk_idx = 0
        batches_iter = iter(batches)

        while True:
            with timing.timed("dataset.collect_next"):
                try:
                    chunk = next(batches_iter)
                except StopIteration:
                    break

            chunk_idx += 1
            n_chunks = chunk_idx
            emitted_rows += chunk.height

            self._diagnostics_chunk(
                chunk_idx=chunk_idx,
                chunk=chunk,
                emitted_rows=emitted_rows,
                started_at=started_at,
            )

            if chunk_idx == 1:
                height = chunk.height
                elapsed_s = time.perf_counter() - started_at
                log.debug(
                    f"{self.__class__.__name__} first chunk: "
                    f"{phase=} "
                    f"{worker_label=} "
                    f"{height=} "
                    f"{elapsed_s=:.3f}",
                )

            if timing.enabled():
                with timing.timed("dataset.materialize_rows"):
                    rows = list(self._rows_from_chunk(chunk))

                timing.count("dataset.rows", len(rows))
                yield from rows
            else:
                yield from self._rows_from_chunk(chunk)

        elapsed_s = time.perf_counter() - started_at
        log.debug(
            f"{self.__class__.__name__} exhausted: "
            f"{phase=} "
            f"{worker_label=} "
            f"{n_chunks=} "
            f"{emitted_rows=} "
            f"{elapsed_s=:.3f}",
        )
