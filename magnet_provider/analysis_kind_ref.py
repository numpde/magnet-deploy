"""Provider-wide defensive envelope for analysis-kind references."""

from __future__ import annotations


MAX_ANALYSIS_KIND_REF_BYTES = 1_024


def is_bounded_analysis_kind_ref(value: object) -> bool:
    """Return whether an exact string fits the shared analysis-kind envelope."""

    if type(value) is not str:
        return False
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return (
        bool(encoded)
        and len(encoded) <= MAX_ANALYSIS_KIND_REF_BYTES
        and value == value.strip()
        and value.isprintable()
    )
