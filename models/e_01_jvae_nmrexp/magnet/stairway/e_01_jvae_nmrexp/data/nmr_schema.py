"""
NMR field schema shared by dataset parsing, memoized rows, and client I/O.

The raw NMRExp generators fix each peak's J-coupling vector at eight slots:
parsed couplings are sorted, then padded with trailing zeros. e01 preserves that
source width through cached rows and model-facing tensors. Client JSON may omit
those trailing zeros; the inference boundary restores this width before the
NMR encoder sees the batch.

The dtypes below describe e01's materialized NMR payload, not every upstream
parquet column. Dataset parsing/preprocessing keeps rows compact; model code
widens numeric fields before learned projections and casts categorical ids to
`torch.long` at embedding boundaries.
"""

import numpy as np

# Matches `J_SLOTS` in the NMRExp dataset generators. A peak may have fewer
# observed couplings, but the stored/model tensor width is fixed to this value.
NMR_J_SLOTS = 8

# Compact dtype for numeric NMR payloads after e01 materialization. The encoder
# applies normalization/projection in fp32 or parameter dtype, so this is a row
# storage/cache choice rather than the arithmetic precision of the model.
NMR_VALUE_DTYPE = np.float16

# Common signed integer dtype for memoized categorical ids. Raw sources use
# smaller unsigned ids in places; e01 normalizes them here and lets embedding
# boundaries cast to `torch.long`.
NMR_ID_DTYPE = np.int32

# Raw numeric fields fitted by `pretrain/nmr_numeric_trafo.py` and consumed by
# `NMRNumericNormalizer`. This is the JSON artifact contract, so it lives with
# the data schema rather than in encoder code imported by the offline fitter.
NMR_NUMERIC_FIELD_ORDER = (
    "shift_lo",
    "shift_hi",
    "integral",
    "mhz",
    "j_vals",
)

# Peak-local values have one row per selected peak. `j_vals` is the only
# multi-column value feature; its last dimension is `NMR_J_SLOTS`.
NMR_PEAK_VALUE_FEATURES = (
    "shift_lo",
    "shift_hi",
    "integral",
    "j_vals",
)

# Peak-local ids are repeated per peak and become embedding indices downstream.
NMR_PEAK_ID_FEATURES = (
    "mult_ids",
    "nuc_ids",
)

# Spectrum-level values are broadcast onto peak rows during preprocessing so
# the collator can build one rectangular peak table per sample.
NMR_SPECTRUM_VALUE_FEATURES = (
    "mhz",
)

# Spectrum-level ids follow the same broadcast-to-peak-row convention as MHz.
NMR_SPECTRUM_ID_FEATURES = (
    "solvent_ids",
)

# Closed feature set expected by `PreprocessedNmrEntry.features` and the
# collator. Keep this explicit so adding/removing a field fails at preprocessing
# rather than silently changing the model batch contract.
NMR_FEATURE_NAMES = (
    *NMR_PEAK_VALUE_FEATURES,
    *NMR_PEAK_ID_FEATURES,
    *NMR_SPECTRUM_VALUE_FEATURES,
    *NMR_SPECTRUM_ID_FEATURES,
)
