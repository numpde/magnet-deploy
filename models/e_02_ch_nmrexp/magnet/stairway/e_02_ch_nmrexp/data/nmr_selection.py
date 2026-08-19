"""Resolve NMR nuclei and choose reported source entries reproducibly."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from magnet.utils.misc import Require

if TYPE_CHECKING:
    from magnet.stairway.e_02_ch_nmrexp.data.transform_preprocess_nmr import (
        PreprocessedNmr,
        PreprocessedNmrEntry,
    )


def load_nucleus_label_to_id(nuc_vocab_path: Path) -> dict[str, int]:
    """Load the source NMR nucleus vocabulary."""

    payload = json.loads(nuc_vocab_path.read_text(encoding="utf-8"))
    label_to_id = payload["label_to_id"]

    Require(isinstance(label_to_id, dict)) | TypeError

    return {str(k): int(v) for (k, v) in label_to_id.items()}


def resolve_source_nucleus_ids(
        labels: Sequence[str],
        *,
        nuc_vocab_path: Path,
) -> tuple[int, ...]:
    """Resolve distinct configured source nuclei in their declared order."""

    Require(isinstance(labels, Sequence) and not isinstance(labels, str)) | TypeError
    Require(labels) | ValueError
    Require(all(type(label) is str for label in labels)) | TypeError

    label_to_id = load_nucleus_label_to_id(nuc_vocab_path)
    for label in labels:
        Require(label in label_to_id) | KeyError(label)

    source_ids = tuple(label_to_id[label] for label in labels)
    Require(len(set(source_ids)) == len(source_ids)) | ValueError
    return source_ids


def resolve_model_nuc_id_by_source_id(
        model_nucleus_labels: Sequence[str],
        *,
        nuc_vocab_path: Path,
) -> dict[int, int]:
    """Resolve ordered model nucleus labels to source-id/model-id pairs."""

    source_ids = resolve_source_nucleus_ids(
        model_nucleus_labels,
        nuc_vocab_path=nuc_vocab_path,
    )
    return {
        source_id: model_nuc_id
        for (model_nuc_id, source_id) in enumerate(source_ids)
    }


def _candidate_score(
        *,
        seed: int,
        epoch: int,
        molecule_identity: str,
        source_nuc_id: int,
        source_entry_index: int,
) -> bytes:
    identity = json.dumps(
        [seed, epoch, molecule_identity, source_nuc_id, source_entry_index],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(identity).digest()


def select_nmr_source_entries(
        nmr: PreprocessedNmr,
        *,
        source_nuc_ids: Sequence[int],
        seed: int,
        epoch: int,
        molecule_identity: str,
) -> tuple[PreprocessedNmrEntry, ...]:
    """Choose one reported entry per available configured nucleus."""

    Require(type(seed) is int) | TypeError
    Require(type(epoch) is int) | TypeError
    Require(epoch >= 0) | ValueError
    Require(type(molecule_identity) is str) | TypeError

    selected: list[PreprocessedNmrEntry] = []
    for source_nuc_id in source_nuc_ids:
        if source_nuc_id not in nmr.entries_by_nuc_id:
            continue

        candidates = nmr.entries_by_nuc_id[source_nuc_id]
        selected.append(max(
            candidates,
            key=lambda entry: (
                _candidate_score(
                    seed=seed,
                    epoch=epoch,
                    molecule_identity=molecule_identity,
                    source_nuc_id=source_nuc_id,
                    source_entry_index=entry.source_entry_index,
                ),
                -entry.source_entry_index,
            ),
        ))

    return tuple(selected)
