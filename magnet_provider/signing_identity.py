"""Define the exact signing identity selected for one provider deployment."""

from __future__ import annotations

from dataclasses import dataclass
import re

from magnet_provider.resource_ref import is_provider_ref


MAX_CREDENTIAL_REF_CHARS = 128
_CREDENTIAL_REF = re.compile(
    r"credential:[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)*",
    re.ASCII,
)
_SIGNING_PROFILES = frozenset({"dev", "dev-local", "run"})


@dataclass(frozen=True, slots=True)
class ProviderSigningIdentity:
    profile: str
    provider_ref: str
    credential_ref: str

    def __post_init__(self) -> None:
        if type(self.profile) is not str or self.profile not in _SIGNING_PROFILES:
            raise ValueError(
                "profile is not supported by the signing credential schema"
            )
        if not is_provider_ref(self.provider_ref):
            raise ValueError("provider_ref must be a bounded provider reference")
        if not is_credential_ref(self.credential_ref):
            raise ValueError("credential_ref must be a bounded credential reference")


def is_credential_ref(value: object) -> bool:
    return (
        type(value) is str
        and len(value) <= MAX_CREDENTIAL_REF_CHARS
        and _CREDENTIAL_REF.fullmatch(value) is not None
    )
