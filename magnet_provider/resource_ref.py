"""Kind-specific resource references consumed from Server A."""

from __future__ import annotations

import re


MAX_JOB_REF_CHARS = 128
MAX_PROVIDER_REF_CHARS = 128
_JOB_REF = re.compile(r"job:[A-Za-z0-9_.-]{1,124}", re.ASCII)
_PROVIDER_REF = re.compile(r"provider:[A-Za-z0-9_.-]{1,119}", re.ASCII)


def is_job_ref(value: object) -> bool:
    """Return whether a value is an exact bounded Server A Job identity."""

    return (
        type(value) is str
        and len(value) <= MAX_JOB_REF_CHARS
        and _JOB_REF.fullmatch(value) is not None
    )


def is_provider_ref(value: object) -> bool:
    """Return whether a value is an exact bounded Server A provider identity."""

    return (
        type(value) is str
        and len(value) <= MAX_PROVIDER_REF_CHARS
        and _PROVIDER_REF.fullmatch(value) is not None
    )
