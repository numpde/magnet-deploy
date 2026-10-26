"""Exclude overlapping selections owned by this provider process."""

from dataclasses import dataclass, field


@dataclass(slots=True, eq=False)
class ProviderAttemptOwnership:
    _claimed: set[str] = field(init=False, default_factory=set, repr=False)

    def claim(self, provider_attempt_key: str, /) -> bool:
        if provider_attempt_key in self._claimed:
            return False
        self._claimed.add(provider_attempt_key)
        return True

    def release(self, provider_attempt_key: str, /) -> None:
        self._claimed.remove(provider_attempt_key)
