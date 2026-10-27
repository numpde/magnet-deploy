"""Classify fatal provider operations with a bounded public reason."""

import re


_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)


class FatalRunError(RuntimeError):
    """The provider operation cannot continue; its cause retains private detail."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or _SAFE_FAILURE_REASON.fullmatch(reason) is None:
            raise ValueError(
                "Cannot report a provider failure: its reason must contain 1 to 160 "
                "lowercase ASCII letters, digits, underscores or colons."
            )
        self.reason = reason
        super().__init__(f"Provider operation stopped: {reason}.")
