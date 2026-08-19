"""Shared tensor dtypes, policy names, and quality-counter keys for e02 batches."""

from __future__ import annotations

import numpy as np


class BatchContract:
    """Single source of truth for collator output dtypes and data-quality labels."""

    GRIMACE_TOKEN_ID_DTYPE = np.int16
    GRIMACE_INDEX_DTYPE = np.int16
    GRIMACE_PROB_DTYPE = np.float16

    # Counts feed sums/cumsums/repeats over flattened batch supervision rows;
    # unlike token ids, they can exceed int16 within a large batch.
    GRIMACE_COUNT_DTYPE = np.int32
