"""Provider-wide defensive envelope for Server A resource references."""

from __future__ import annotations

import re


MAX_RESOURCE_REF_BYTES = 1024
_RESOURCE_REF = re.compile(r"[a-z][a-z0-9_]*:[A-Za-z0-9_.-]+", re.ASCII)


def is_bounded_resource_ref(value: object) -> bool:
    """Return whether an exact string fits the shared defensive envelope."""

    return (
        type(value) is str
        and len(value) <= MAX_RESOURCE_REF_BYTES
        and _RESOURCE_REF.fullmatch(value) is not None
    )
