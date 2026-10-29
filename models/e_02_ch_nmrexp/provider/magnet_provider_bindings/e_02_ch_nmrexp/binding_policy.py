"""Define serialization-neutral provider-binding policy."""

from __future__ import annotations

from dataclasses import dataclass
import math

from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy


MAX_RUNNER_STARTUP_SECONDS = 45.0


@dataclass(frozen=True, slots=True, kw_only=True)
class RunnerPolicy:
    """Retain the timeout envelope of the selected runner adapter."""

    startup_timeout_seconds: float
    request_timeout_seconds: float

    def __post_init__(self) -> None:
        startup = _positive_timeout(
            self.startup_timeout_seconds,
            "runner startup timeout",
        )
        if startup > MAX_RUNNER_STARTUP_SECONDS:
            raise ValueError("runner startup timeout exceeds the maximum")
        request = _positive_timeout(
            self.request_timeout_seconds,
            "runner request timeout",
        )
        object.__setattr__(self, "startup_timeout_seconds", startup)
        object.__setattr__(self, "request_timeout_seconds", request)


@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterPolicy:
    """Combine generic OpenAI call policy with the aggregate deadline."""

    call_policy: OpenAIChatCallPolicy
    interpretation_timeout_seconds: float

    def __post_init__(self) -> None:
        if type(self.call_policy) is not OpenAIChatCallPolicy:
            raise TypeError("call_policy must be an OpenAIChatCallPolicy")
        timeout = _positive_timeout(
            self.interpretation_timeout_seconds,
            "interpretation timeout",
        )
        object.__setattr__(self, "interpretation_timeout_seconds", timeout)


@dataclass(frozen=True, slots=True, kw_only=True)
class BindingConfig:
    """Retain the complete prepared timeout policy."""

    runner: RunnerPolicy
    interpreter: InterpreterPolicy
    max_retries: int

    def __post_init__(self) -> None:
        if type(self.max_retries) is not int or self.max_retries not in (0, 1):
            raise ValueError("Cannot configure scientific retries: max_retries must be 0 or 1.")
        if type(self.runner) is not RunnerPolicy:
            raise TypeError("runner must be a RunnerPolicy")
        if type(self.interpreter) is not InterpreterPolicy:
            raise TypeError("interpreter must be an InterpreterPolicy")


def _positive_timeout(value: object, name: str) -> float:
    try:
        valid = (
            type(value) in (int, float)
            and math.isfinite(value)
            and value > 0
        )
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and positive")
    return float(value)
