"""Analysis-kind catalog keys consumed from Server A."""

from __future__ import annotations

import re


MAX_ANALYSIS_KIND_REF_CHARS = 128
_ANALYSIS_KIND_REF = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)


def is_analysis_kind_ref(value: object) -> bool:
    """Return whether a value is an exact bounded lower-snake catalog key."""

    return (
        type(value) is str
        and len(value) <= MAX_ANALYSIS_KIND_REF_CHARS
        and _ANALYSIS_KIND_REF.fullmatch(value) is not None
    )
