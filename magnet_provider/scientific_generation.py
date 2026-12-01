"""Dependency-light SDK values shared by the two molecular generators.

The pinned scientific modules declare these values beside Torch imports. These
records let the API parent describe operations without importing that runtime.
They carry native generation values; the session owns the public report format.
"""

from dataclasses import dataclass
from enum import auto

from provider_core.contribution_errors import ErrorCode


class RejectionCode(ErrorCode):
    INPUT_REJECTED = auto()


@dataclass(frozen=True)
class DecodeOptions:
    max_new_tokens: int
    min_new_tokens: int
    num_return_sequences: int
    num_beams: int
    do_sample: bool
    top_k: int | None
    top_p: float | None
    temperature: float
    use_cache: bool


@dataclass(frozen=True)
class Candidate:
    token_ids: tuple[int, ...]
    tokens: tuple[str, ...]
    log_probability: float
    token_count: int
    terminated: bool

    @property
    def text(self) -> str:
        return "".join(self.tokens)


@dataclass(frozen=True)
class Generation:
    candidates: tuple[Candidate, ...]


@dataclass(frozen=True)
class AcceptedInput:
    """Successful loaded-codec admission; no calculation has run yet."""
