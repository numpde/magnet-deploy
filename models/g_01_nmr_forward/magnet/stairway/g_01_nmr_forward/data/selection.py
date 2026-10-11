"""Resolve NMR nuclei and choose eligible source entries reproducibly.

Provenance: retains E02's nucleus-vocabulary lookup, SHA256 candidate score,
and source-index tie break.
Adaptation: scores prepared SpectrumTarget entries independently for each
available H/C nucleus using molecule identity, selection seed, and epoch.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

from magnet.stairway.g_01_nmr_forward.data.targets import SpectrumTarget
from magnet.utils.misc import Require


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


def select_spectrum_targets(
        candidates_by_nuc_id: dict[int, tuple[SpectrumTarget, ...]],
        *,
        source_nuc_ids: Sequence[int],
        seed: int,
        epoch: int,
        molecule_identity: str,
) -> tuple[SpectrumTarget, ...]:
    """Choose one eligible entry per available configured nucleus."""

    Require(type(seed) is int) | TypeError
    Require(type(epoch) is int) | TypeError
    Require(epoch >= 0) | ValueError
    Require(type(molecule_identity) is str) | TypeError

    selected: list[SpectrumTarget] = []
    for source_nuc_id in source_nuc_ids:
        if source_nuc_id not in candidates_by_nuc_id:
            continue

        candidates = candidates_by_nuc_id[source_nuc_id]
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
