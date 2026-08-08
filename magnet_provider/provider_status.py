"""Own provider lifecycle projection and its atomic status-file contract."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
import os
from pathlib import Path
import tempfile
from typing import cast, Protocol

from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


STATUS_PATH = Path("/run/magnet-provider/status")


class ProviderHoldStatus(StrEnum):
    RECONCILIATION = "held:reconciliation"
    ATTEMPT_CONFLICT = "held:attempt_conflict"
    ATTEMPT_IN_PROGRESS = "held:attempt_in_progress"
    FEED_CAPACITY = "unready:feed_capacity"


_HOLD_STATUS_PRECEDENCE = tuple(status.value for status in ProviderHoldStatus)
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


class ProviderAttemptRecoveryStatusBoard(Protocol):
    stop_event: asyncio.Event

    def set_attempt_recovery_server_available(
        self, available: bool, /
    ) -> None: ...

    def set_attempt_recovery_terminal_redelivery(
        self, active: bool, /
    ) -> None: ...

    def publish_attempt_recovery_reconciliation(self) -> None: ...

    def publish_fatal(self) -> None: ...


def require_provider_attempt_recovery_status_board(
    value: object,
    /,
) -> ProviderAttemptRecoveryStatusBoard:
    if not isinstance(getattr(value, "stop_event", None), asyncio.Event):
        raise TypeError("provider startup recovery stop event is invalid")
    for port in (
        "set_attempt_recovery_server_available",
        "set_attempt_recovery_terminal_redelivery",
        "publish_attempt_recovery_reconciliation",
        "publish_fatal",
    ):
        if not callable(getattr(value, port, None)):
            raise TypeError("provider startup recovery status ports are invalid")
    return cast(ProviderAttemptRecoveryStatusBoard, value)


class AnalysisLaneTerminalStatusBoard(Protocol):
    def set_terminal_redelivery(
        self, implementation_ref: str, active: bool, /
    ) -> None: ...


def require_analysis_lane_terminal_status_board(
    value: object,
    /,
) -> AnalysisLaneTerminalStatusBoard:
    if not callable(getattr(value, "set_terminal_redelivery", None)):
        raise TypeError("analysis lane terminal status board port is invalid")
    return cast(AnalysisLaneTerminalStatusBoard, value)


class AnalysisLaneControlStatusBoard(
    AnalysisLaneTerminalStatusBoard,
    Protocol,
):
    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...

    def set_analysis_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...


def require_analysis_lane_control_status_board(
    value: object,
    /,
) -> AnalysisLaneControlStatusBoard:
    require_analysis_lane_terminal_status_board(value)
    for port in (
        "set_attempt_observation_available",
        "set_analysis_available",
    ):
        if not callable(getattr(value, port, None)):
            raise TypeError("analysis lane control status board ports are invalid")
    return cast(AnalysisLaneControlStatusBoard, value)


class AnalysisLaneHoldStatusBoard(Protocol):
    stop_event: asyncio.Event

    def set_hold(
        self,
        *,
        implementation_ref: str,
        status: ProviderHoldStatus,
    ) -> None: ...


def require_analysis_lane_hold_status_board(
    value: object,
    /,
) -> AnalysisLaneHoldStatusBoard:
    if not isinstance(getattr(value, "stop_event", None), asyncio.Event):
        raise TypeError("analysis lane hold status stop event is invalid")
    if not callable(getattr(value, "set_hold", None)):
        raise TypeError("analysis lane hold status port is invalid")
    return cast(AnalysisLaneHoldStatusBoard, value)


class AnalysisLaneRecoveryStatusBoard(
    AnalysisLaneTerminalStatusBoard,
    AnalysisLaneHoldStatusBoard,
    Protocol,
):
    def publish_fatal(self) -> None: ...


def require_analysis_lane_recovery_status_board(
    value: object,
    /,
) -> AnalysisLaneRecoveryStatusBoard:
    require_analysis_lane_terminal_status_board(value)
    require_analysis_lane_hold_status_board(value)
    if not callable(getattr(value, "publish_fatal", None)):
        raise TypeError("analysis lane recovery status board port is invalid")
    return cast(AnalysisLaneRecoveryStatusBoard, value)


class AnalysisLaneStatusBoard(
    AnalysisLaneControlStatusBoard,
    AnalysisLaneRecoveryStatusBoard,
    Protocol,
):
    def set_processor_ready(
        self, implementation_ref: str, ready: bool, /
    ) -> None: ...

    def set_feed_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...

    def revalidate_processor_after_terminal(
        self, implementation_ref: str, /
    ) -> None: ...


def require_analysis_lane_status_board(
    value: object,
    /,
) -> AnalysisLaneStatusBoard:
    require_analysis_lane_control_status_board(value)
    require_analysis_lane_recovery_status_board(value)
    for port in (
        "set_processor_ready",
        "set_feed_available",
        "revalidate_processor_after_terminal",
    ):
        if not callable(getattr(value, port, None)):
            raise TypeError("analysis lane status board ports are invalid")
    return cast(AnalysisLaneStatusBoard, value)


@dataclass(slots=True)
class _AnalysisLaneStatusFacts:
    processor_ready: bool | None = None
    feed_available: bool = False
    attempt_observation_available: bool = True
    analysis_available: bool = True
    terminal_redelivery: bool = False
    hold_status: ProviderHoldStatus | None = None


@dataclass(slots=True)
class _ProviderAttemptRecoveryStatusFacts:
    server_available: bool = True
    terminal_redelivery: bool = False
    reconciliation_required: bool = False


@dataclass(slots=True)
class ProviderStatusBoard:
    path: Path
    implementation_refs: tuple[str, ...]
    stop_event: asyncio.Event
    _last_status: str | None = field(init=False, default=None)
    _fatal: bool = field(init=False, default=False)
    _stopping: bool = field(init=False, default=False)
    _attempt_recovery: _ProviderAttemptRecoveryStatusFacts = field(init=False)
    _facts: dict[str, _AnalysisLaneStatusFacts] = field(init=False)

    def __post_init__(self) -> None:
        self._attempt_recovery = _ProviderAttemptRecoveryStatusFacts()
        self._facts = {
            ref: _AnalysisLaneStatusFacts() for ref in self.implementation_refs
        }

    def set_processor_ready(self, implementation_ref: str, ready: bool, /) -> None:
        self._require_boolean(ready)
        self._lane(implementation_ref).processor_ready = ready
        self._publish_projection()

    def set_attempt_recovery_server_available(
        self, available: bool, /
    ) -> None:
        self._require_boolean(available)
        self._attempt_recovery.server_available = available
        self._publish_projection()

    def set_attempt_recovery_terminal_redelivery(
        self, active: bool, /
    ) -> None:
        self._require_boolean(active)
        self._attempt_recovery.terminal_redelivery = active
        self._publish_projection()

    def publish_attempt_recovery_reconciliation(self) -> None:
        self._attempt_recovery.reconciliation_required = True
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

    def set_hold(
        self,
        *,
        implementation_ref: str,
        status: ProviderHoldStatus,
    ) -> None:
        if type(status) is not ProviderHoldStatus:
            raise TypeError("provider hold status type is invalid")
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
        if self._attempt_recovery.reconciliation_required:
            return ProviderHoldStatus.RECONCILIATION.value
        if self._attempt_recovery.terminal_redelivery:
            return "unready:terminal_redelivery"
        if not self._attempt_recovery.server_available:
            return "unready:server_a"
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
            return facts.hold_status.value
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
