"""Small batch-shape helpers shared by runtime probes and audits."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from magnet.utils.misc import Require


def collated_row_count(batch: Mapping[str, Any]) -> int:
    """
    Return the row count that downstream code can actually index.

    `batch["size"]` is upstream metadata. After molecule filtering it can lag
    behind row-bearing tensors, so sampling must trust the arrays it later
    indexes instead of the metadata counter.
    """

    counts = []

    if "smiles" in batch:
        counts.append(("smiles", len(batch["smiles"])))

    for key in ("input_ids", "attention_mask", "nmr_mask"):
        value = batch.get(key)

        if value is not None:
            counts.append((key, int(value.shape[0])))

    if counts:
        # `size` is allowed to be stale metadata; row-bearing arrays are not.
        # Probes/audits index these arrays directly, so disagreement here is a
        # broken collator contract rather than a sampling choice.
        row_count = counts[0][1]
        Require(all(count == row_count for (_key, count) in counts)) | ValueError(dict(counts))
        return row_count

    return int(batch["size"])
