"""Own provider lifecycle projection and its atomic status-file contract."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import tempfile

from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


STATUS_PATH = Path("/run/magnet-provider/status")

_HOLD_STATUS_PRECEDENCE = (
    "held:reconciliation",
    "held:attempt_conflict",
    "held:attempt_in_progress",
    "unready:feed_capacity",
)
_LANE_STATUS_PRECEDENCE = _HOLD_STATUS_PRECEDENCE + (
    "unready:terminal_redelivery",
    "unready:processor",
    "unready:server_a",
    "unready:analysis",
)
_STATUS_VALUES = frozenset(
    (*_LANE_STATUS_PRECEDENCE, "ready", "stopping", "unready:fatal")
)
_STATUS_MAX_BYTES = max(len(value) for value in _STATUS_VALUES) + 1


class StatusPublishError(RuntimeError):
    """The sole lifecycle record could not be replaced atomically."""


@dataclass(slots=True)
class _AnalysisLaneStatusFacts:
    processor_ready: bool | None = None
    feed_available: bool = False
    attempt_observation_available: bool = True
    analysis_available: bool = True
    terminal_redelivery: bool = False
    hold_status: str | None = None


@dataclass(slots=True)
class ProviderStatusBoard:
    path: Path
    implementation_refs: tuple[str, ...]
    stop_event: asyncio.Event
    _last_status: str | None = field(init=False, default=None)
    _fatal: bool = field(init=False, default=False)
    _stopping: bool = field(init=False, default=False)
    _facts: dict[str, _AnalysisLaneStatusFacts] = field(init=False)

    def __post_init__(self) -> None:
        self._facts = {
            ref: _AnalysisLaneStatusFacts() for ref in self.implementation_refs
        }

    def set_processor_ready(self, implementation_ref: str, ready: bool, /) -> None:
        self._require_boolean(ready)
        self._lane(implementation_ref).processor_ready = ready
        self._publish_projection()

    def set_feed_available(self, implementation_ref: str, available: bool, /) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).feed_available = available
        self._publish_projection()

    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).attempt_observation_available = available
        self._publish_projection()

    def set_analysis_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        self._require_boolean(available)
        self._lane(implementation_ref).analysis_available = available
        self._publish_projection()

    def set_terminal_redelivery(
        self, implementation_ref: str, active: bool, /
    ) -> None:
        self._require_boolean(active)
        facts = self._lane(implementation_ref)
        if facts.terminal_redelivery is active:
            return
        facts.terminal_redelivery = active
        self._publish_projection()

    def revalidate_processor_after_terminal(
        self, implementation_ref: str, /
    ) -> None:
        facts = self._lane(implementation_ref)
        facts.terminal_redelivery = False
        facts.attempt_observation_available = True
        facts.analysis_available = True
        facts.processor_ready = False
        self._publish_projection()

    def set_hold(self, *, implementation_ref: str, status: str) -> None:
        if status not in _HOLD_STATUS_PRECEDENCE:
            raise ValueError("invalid provider hold status")
        self._lane(implementation_ref).hold_status = status
        self._publish_projection()

    def publish_fatal(self) -> None:
        if not self.stop_event.is_set() and not self._stopping:
            self._fatal = True
            self._publish_projection()

    def publish_stopping(self) -> None:
        if not self._stopping:
            self._publish("stopping")
            self._stopping = True

    def _publish(self, status: str) -> None:
        if status == self._last_status:
            return
        _replace_status(self.path, status)
        self._last_status = status

    def _publish_projection(self) -> None:
        if self.stop_event.is_set() or self._stopping:
            return
        status = self._project()
        if status is not None:
            self._publish(status)

    def _project(self) -> str | None:
        if self._fatal:
            return "unready:fatal"
        statuses = tuple(self._lane_status(ref) for ref in self.implementation_refs)
        if len(statuses) == 1 and statuses[0] == "unready:processor":
            only_facts = self._facts[self.implementation_refs[0]]
            if only_facts.processor_ready is None:
                return None
        for candidate in _LANE_STATUS_PRECEDENCE:
            if candidate in statuses:
                return candidate
        if statuses and all(status == "ready" for status in statuses):
            return "ready"
        return None

    def _lane_status(self, implementation_ref: str) -> str | None:
        facts = self._lane(implementation_ref)
        if facts.hold_status is not None:
            return facts.hold_status
        if facts.terminal_redelivery:
            return "unready:terminal_redelivery"
        if facts.processor_ready is not True:
            return "unready:processor"
        if not facts.feed_available or not facts.attempt_observation_available:
            return "unready:server_a" if facts.processor_ready else None
        if not facts.analysis_available:
            return "unready:analysis"
        return "ready" if facts.processor_ready else None

    def _lane(self, implementation_ref: str) -> _AnalysisLaneStatusFacts:
        return self._facts[implementation_ref]

    @staticmethod
    def _require_boolean(value: object) -> None:
        if type(value) is not bool:
            raise TypeError("status availability fact must be an exact bool")


def _replace_status(path: Path, status_value: str) -> None:
    """Atomically publish one complete healthcheck-visible status value."""

    if status_value not in _STATUS_VALUES:
        raise ValueError("invalid provider status")
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            dir=path.parent,
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as status_file:
                descriptor = -1
                status_file.write(status_value.encode("ascii") + b"\n")
                status_file.flush()
            os.replace(temporary_name, path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
    except OSError:
        raise StatusPublishError() from None


def read_provider_status(path: Path) -> str:
    try:
        raw = read_bounded_regular_file(path, maximum_bytes=_STATUS_MAX_BYTES)
    except LocalInputSnapshotError as error:
        if error.reason is LocalInputFailureReason.TOO_LARGE:
            raise ValueError("provider local file is too large") from None
        raise ValueError("provider local file is unreadable") from None
    try:
        status_value = raw[:-1].decode("ascii")
    except UnicodeError:
        raise ValueError("provider status is invalid") from None
    if not raw.endswith(b"\n") or status_value not in _STATUS_VALUES:
        raise ValueError("provider status is invalid")
    return status_value
