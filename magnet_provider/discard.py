"""Make deliberate loss of a meaningful value visible at its consumer."""

from __future__ import annotations


def discard(value: object, /) -> None:
    """Consume a value whose producer could not omit it from its result.

    Use this only at a real ownership boundary where retaining, logging, or
    projecting the value would be wrong. Ordinary unused intermediates do not
    need ceremonial disposal.
    """

    del value
