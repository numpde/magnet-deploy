"""Define serialization-neutral E01 provider-binding policy."""

from __future__ import annotations

from dataclasses import dataclass
import math

from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy


E01_MAX_RUNNER_STARTUP_SECONDS = 45.0


@dataclass(frozen=True, slots=True, kw_only=True)
class E01RunnerPolicy:
    """Retain the timeout envelope of the selected E01 runner adapter."""

    startup_timeout_seconds: float
    request_timeout_seconds: float

    def __post_init__(self) -> None:
        startup = _runner_startup_timeout(self.startup_timeout_seconds)
        request = _positive_timeout(self.request_timeout_seconds, "runner request")
        object.__setattr__(self, "startup_timeout_seconds", startup)
        object.__setattr__(self, "request_timeout_seconds", request)


@dataclass(frozen=True, slots=True, kw_only=True)
class E01InterpreterPolicy:
    """Combine generic OpenAI call policy with E01's aggregate deadline."""

    call_policy: OpenAIChatCallPolicy
    interpretation_timeout_seconds: float

    def __post_init__(self) -> None:
        if type(self.call_policy) is not OpenAIChatCallPolicy:
            raise TypeError("call_policy must be an exact OpenAIChatCallPolicy")
        timeout = _positive_timeout(
            self.interpretation_timeout_seconds,
            "interpretation timeout",
        )
        object.__setattr__(self, "interpretation_timeout_seconds", timeout)


@dataclass(frozen=True, slots=True, kw_only=True)
class E01BindingConfig:
    """Retain the prepared timeout policy understood by the E01 binding."""

    runner: E01RunnerPolicy
    interpreter: E01InterpreterPolicy

    def __post_init__(self) -> None:
        if type(self.runner) is not E01RunnerPolicy:
            raise TypeError("runner must be an exact E01RunnerPolicy")
        if type(self.interpreter) is not E01InterpreterPolicy:
            raise TypeError("interpreter must be an exact E01InterpreterPolicy")


def _positive_timeout(value: object, name: str) -> float:
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _runner_startup_timeout(value: object) -> float:
    timeout = _positive_timeout(value, "runner startup timeout")
    if timeout > E01_MAX_RUNNER_STARTUP_SECONDS:
        raise ValueError("runner startup timeout exceeds the E01 maximum")
    return timeout
