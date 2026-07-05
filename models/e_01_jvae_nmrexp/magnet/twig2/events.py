from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

DoneStatus = Literal["ok", "failed", "cancelled"]
ProgressKind = Literal[
    "start",
    "advance",
    "set_completed",
    "set_total",
    "set_text",
    "set_meta",
    "close",
]


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    source: str
    task: str
    kind: ProgressKind
    delta: int = 0
    completed: int | None = None
    total: int | None = None
    text: str | None = None
    unit: str | None = None
    meta: dict[str, Any] | None = None
    status: DoneStatus | None = None


@dataclass(frozen=True, slots=True)
class ListenerStop:
    reason: str = "stop"
