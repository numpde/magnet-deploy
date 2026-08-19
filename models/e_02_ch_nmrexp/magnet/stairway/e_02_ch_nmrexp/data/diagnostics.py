"""Optional Polars-streaming diagnostics for the e02 source dataset."""

from __future__ import annotations

import os
import time
from pathlib import Path

import polars as pl

from magnet import log


class E02DatasetDiagnosticsMixin:
    """
    Log memory, plan shape, and early chunk metadata when diagnostics are enabled.

    The mixin keeps exploratory logging out of the dataset's core iteration path
    while preserving the exact same lazy plan.
    """

    @staticmethod
    def _rss_mb() -> float:
        statm = Path("/proc/self/statm")
        fields = statm.read_text(encoding="utf-8").split()
        resident_pages = int(fields[1])
        return resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024.0 * 1024.0)

    def _log_physical_plan_highlights(self, rows: pl.LazyFrame, *, engine: str) -> None:
        plan = rows.show_graph(
            engine=engine,
            plan_stage="physical",
            raw_output=True,
            show=False,
        )
        lines = [
            f"{self.__class__.__name__} physical plan:",
            f"  {'merge-join' in plan = },",
            f"  {'equi-join' in plan = },",
            f"  {'hash-join' in plan = },",
            f"  {'in-memory-join' in plan = },",
        ]
        for line in plan.splitlines():
            lowered = line.lower()
            if "join" in lowered or "hint.sorted" in lowered or "multi-scan" in lowered or "filter" in lowered:
                lines.append(f"  {line}")

        log.debug("\n".join(lines))

    def _diagnostics_iter_start(self, rows: pl.LazyFrame) -> float:
        started_at = time.perf_counter()

        if not self.cfg_diagnostics.enabled:
            return started_at

        phase = self.phase
        read_chunk_size = self.cfg_read_chunk_size
        streaming_chunk_size = self.cfg_streaming_chunk_size
        collect_engine = self.cfg_collect_engine
        maintain_order = self.cfg_collect_maintain_order
        rss_mb = self._rss_mb()
        log.debug(
            f"{self.__class__.__name__} diagnostics iter: "
            f"{phase=} "
            f"{read_chunk_size=} "
            f"{streaming_chunk_size=} "
            f"{collect_engine=} "
            f"{maintain_order=} "
            f"{rss_mb=:.2f}"
        )

        if self.cfg_diagnostics.print_plan:
            self._log_physical_plan_highlights(rows, engine=self.cfg_collect_engine)
            rss_mb = self._rss_mb()
            elapsed_s = time.perf_counter() - started_at
            log.debug(
                f"{self.__class__.__name__} diagnostics after plan: "
                f"{rss_mb=:.2f} "
                f"{elapsed_s=:.3f}"
            )

        return started_at

    def _diagnostics_after_collect_batches_call(self, *, started_at: float) -> None:
        if not self.cfg_diagnostics.enabled:
            return

        rss_mb = self._rss_mb()
        elapsed_s = time.perf_counter() - started_at
        log.debug(
            f"{self.__class__.__name__} diagnostics after collect_batches call: "
            f"{rss_mb=:.2f} "
            f"{elapsed_s=:.3f}"
        )

    def _diagnostics_chunk(
            self,
            *,
            chunk_idx: int,
            chunk: pl.DataFrame,
            emitted_rows: int,
            started_at: float,
    ) -> None:
        if not self.cfg_diagnostics.enabled:
            return

        if not self.cfg_diagnostics.print_chunks:
            return

        if chunk_idx > self.cfg_diagnostics.max_chunks:
            return

        smiles = chunk.get_column("smiles")
        height = chunk.height
        first_smiles = smiles[0]
        last_smiles = smiles[-1]
        estimated_size_mb = chunk.estimated_size() / (1024.0 * 1024.0)
        rss_mb = self._rss_mb()
        elapsed_s = time.perf_counter() - started_at
        log.debug(
            f"{self.__class__.__name__} diagnostics chunk: "
            f"{chunk_idx=} "
            f"{height=} "
            f"{emitted_rows=} "
            f"{first_smiles=!r} "
            f"{last_smiles=!r} "
            f"{estimated_size_mb=:.2f} "
            f"{rss_mb=:.2f} "
            f"{elapsed_s=:.3f}"
        )
