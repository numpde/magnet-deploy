"""Shared tensor dtypes, policy names, and quality-counter keys for e01 batches."""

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

    MISSING_SHIFT_POLICY_RAISE = "raise"
    MISSING_SHIFT_POLICY_MASK_SAMPLE = "mask_sample"
    MISSING_SHIFT_POLICY_DROP_SAMPLE = "drop_sample"
    MISSING_SHIFT_POLICIES = (
        MISSING_SHIFT_POLICY_RAISE,
        MISSING_SHIFT_POLICY_MASK_SAMPLE,
        MISSING_SHIFT_POLICY_DROP_SAMPLE,
    )

    MISSING_MHZ_POLICY_RAISE = "raise"
    MISSING_MHZ_POLICY_DROP_SAMPLE = "drop_sample"
    MISSING_MHZ_POLICY_IMPUTE = "impute"
    MISSING_MHZ_POLICIES = (
        MISSING_MHZ_POLICY_RAISE,
        MISSING_MHZ_POLICY_DROP_SAMPLE,
        MISSING_MHZ_POLICY_IMPUTE,
    )

    MISSING_INTEGRAL_POLICY_RAISE = "raise"
    MISSING_INTEGRAL_POLICY_IMPUTE = "impute"
    MISSING_INTEGRAL_POLICIES = (
        MISSING_INTEGRAL_POLICY_RAISE,
        MISSING_INTEGRAL_POLICY_IMPUTE,
    )

    BATCH_COUNTER_N_MASKED_SAMPLES = "n_masked_samples"
    BATCH_COUNTER_N_DROPPED_MISSING_SHIFT = "n_dropped_missing_shift"
    BATCH_COUNTER_N_DROPPED_MISSING_MHZ = "n_dropped_missing_mhz"
    BATCH_COUNTER_N_DEFAULTED_MISSING_MHZ = "n_defaulted_missing_mhz"
    BATCH_COUNTER_N_DEFAULTED_MISSING_INTEGRAL = "n_defaulted_missing_integral"
    BATCH_QUALITY_COUNTER_KEYS = (
        BATCH_COUNTER_N_MASKED_SAMPLES,
        BATCH_COUNTER_N_DROPPED_MISSING_SHIFT,
        BATCH_COUNTER_N_DROPPED_MISSING_MHZ,
        BATCH_COUNTER_N_DEFAULTED_MISSING_MHZ,
        BATCH_COUNTER_N_DEFAULTED_MISSING_INTEGRAL,
    )

    @classmethod
    def zero_batch_quality_counters(cls) -> dict[str, int]:
        """Return a complete counter dict so downstream logging never probes keys."""

        return { key: 0 for key in cls.BATCH_QUALITY_COUNTER_KEYS }
