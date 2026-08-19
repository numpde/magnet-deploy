"""
NMR field schema shared by dataset parsing, memoized rows, and client I/O.

The raw NMRExp generators fix each peak's J-coupling vector at eight slots:
parsed couplings are sorted, then padded with trailing zeros. e02 preserves that
source width through cached rows and model-facing tensors. Client JSON may omit
those trailing zeros; the inference boundary restores this width before the
NMR encoder sees the batch.

The dtypes below describe e02's materialized NMR payload, not every upstream
parquet column. Dataset parsing/preprocessing keeps rows compact; model code
widens numeric fields before learned projections and casts categorical ids to
`torch.long` at embedding boundaries.
"""

import numpy as np

# Matches `J_SLOTS` in the NMRExp dataset generators. A peak may have fewer
# observed couplings, but the stored/model tensor width is fixed to this value.
NMR_J_SLOTS = 8

# Compact dtype for numeric NMR payloads after e02 materialization. The encoder
# applies normalization/projection in fp32 or parameter dtype, so this is a row
# storage/cache choice rather than the arithmetic precision of the model.
NMR_VALUE_DTYPE = np.float16

# Shift intervals stay float32 because subtracting fp16 endpoints can erase
# narrow 13C peak widths before the model derives its semantic features.
NMR_SHIFT_DTYPE = np.float32

# Common signed integer dtype for memoized categorical ids. Raw sources use
# smaller unsigned ids in places; e02 normalizes them here and lets embedding
# boundaries cast to `torch.long`.
NMR_ID_DTYPE = np.int32

# Measurement state is categorical, never a replacement numeric value.
NMR_STATUS_DTYPE = np.uint8
NMR_STATUS_ABSENT = 0
NMR_STATUS_OBSERVED = 1
NMR_STATUS_MISSING = 2
NMR_STATUS_INVALID = 3

# Peak-local values have one row per selected peak. `j_vals` is the only
# multi-column value feature; its last dimension is `NMR_J_SLOTS`.
NMR_PEAK_VALUE_FEATURES = (
    "shift_lo",
    "shift_hi",
    "integral",
    "j_vals",
)

NMR_MEASUREMENT_STATUS_FEATURES = (
    "shift_status",
    "integral_status",
    "j_status",
    "mhz_status",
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
    *NMR_MEASUREMENT_STATUS_FEATURES,
    *NMR_PEAK_ID_FEATURES,
    *NMR_SPECTRUM_VALUE_FEATURES,
    *NMR_SPECTRUM_ID_FEATURES,
)
