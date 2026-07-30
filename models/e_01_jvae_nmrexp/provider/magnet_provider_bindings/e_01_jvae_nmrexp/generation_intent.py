"""Caller-visible generation choices interpreted for the E01 implementation."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class GenerationIntent:
    """Generation intent recovered from freeform input.

    The value is deliberately empty until E01 accepts a client-visible
    generation choice.  Keeping it distinct from the decoder policy prevents
    model execution settings from becoming caller semantics by proximity.
    """

