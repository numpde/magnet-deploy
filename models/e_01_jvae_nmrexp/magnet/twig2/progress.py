from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable, Iterable, Iterator, Literal, TextIO

from .events import DoneStatus, ProgressEvent


class ProgressReporter:
    class Task:
        __slots__ = ("_reporter", "task", "_closed")

        def __init__(self, reporter: "ProgressReporter", task: str) -> None:
            self._reporter = reporter
            self.task = str(task)
            self._closed = False

        def __enter__(self) -> "ProgressReporter.Task":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            self.close("failed" if exc_type else "ok")
            return False

        def advance(self, delta: int = 1) -> None:
            self._reporter.advance(self.task, delta)

        def set_completed(self, completed: int) -> None:
            self._reporter.set_completed(self.task, completed)

        def set_total(self, total: int) -> None:
            self._reporter.set_total(self.task, total)

        def set_text(self, text: str) -> None:
            self._reporter.set_text(self.task, text)

        def set_meta(self, meta: dict[str, Any]) -> None:
            self._reporter.set_meta(self.task, meta)

        def close(self, status: DoneStatus = "ok") -> None:
            if not self._closed:
                self._reporter.close(self.task, status=status)
                self._closed = True

    def __init__(
        self,
        sink: Callable[[ProgressEvent], None],
        source: str,
        *,
        throttle_s: float = 0.1,
    ) -> None:
        if not callable(sink):
            raise TypeError("sink must be callable")

        self._sink = sink
        self._source = str(source)
        self._throttle_s = float(throttle_s)
        self._pending: dict[str, int] = {}
        self._last_emit: dict[str, float] = {}
        self._open: set[str] = set()

    def _require_open(self, task: str) -> None:
        if task not in self._open:
            raise KeyError(f"task is not open: {task!r}")

    def _emit(self, event: ProgressEvent) -> None:
        self._sink(event)

    def start(
        self,
        task: str,
        *,
        total: int | None = None,
        text: str | None = None,
        unit: str | None = None,
    ) -> "ProgressReporter.Task":
        task_name = str(task)
        self._pending[task_name] = 0
        self._last_emit[task_name] = float("-inf")
        self._open.add(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="start",
                total=total,
                text=text,
                unit=unit,
            ),
        )
        return ProgressReporter.Task(self, task_name)

    def task(
        self,
        task: str,
        *,
        total: int | None = None,
        text: str | None = None,
        unit: str | None = None,
    ) -> "ProgressReporter.Task":
        return self.start(task, total=total, text=text, unit=unit)

    def advance(self, task: str, delta: int = 1) -> None:
        task_name = str(task)
        self._require_open(task_name)

        delta_value = int(delta)
        if delta_value < 0:
            raise ValueError("delta must be non-negative")

        if delta_value == 0:
            return

        pending = self._pending.get(task_name, 0) + delta_value
        self._pending[task_name] = pending

        now = monotonic()
        last_emit = self._last_emit.get(task_name, float("-inf"))
        if (now - last_emit) >= self._throttle_s:
            self.flush(task_name)

    def flush(self, task: str) -> None:
        task_name = str(task)
        self._require_open(task_name)
        pending = self._pending.get(task_name, 0)
        if pending <= 0:
            return

        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="advance",
                delta=pending,
            ),
        )
        self._pending[task_name] = 0
        self._last_emit[task_name] = monotonic()

    def set_completed(self, task: str, completed: int) -> None:
        task_name = str(task)
        self._require_open(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="set_completed",
                completed=int(completed),
            ),
        )

    def set_total(self, task: str, total: int) -> None:
        task_name = str(task)
        self._require_open(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="set_total",
                total=int(total),
            ),
        )

    def set_text(self, task: str, text: str) -> None:
        task_name = str(task)
        self._require_open(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="set_text",
                text=str(text),
            ),
        )

    def set_meta(self, task: str, meta: dict[str, Any]) -> None:
        task_name = str(task)
        self._require_open(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="set_meta",
                meta=dict(meta),
            ),
        )

    def close(self, task: str, *, status: DoneStatus = "ok") -> None:
        task_name = str(task)
        self._require_open(task_name)
        self.flush(task_name)
        self._emit(
            ProgressEvent(
                source=self._source,
                task=task_name,
                kind="close",
                status=status,
            ),
        )
        self._pending.pop(task_name, None)
        self._last_emit.pop(task_name, None)
        self._open.remove(task_name)

    def iter(
        self,
        iterable: Iterable[Any],
        *,
        task: str,
        total: int | None = None,
        text: str | None = None,
        unit: str | None = None,
    ) -> Iterator[Any]:
        with self.start(task, total=total, text=text, unit=unit):
            for item in iterable:
                yield item
                self.advance(task, 1)


@dataclass(slots=True)
class _TaskState:
    task: str | None = None
    completed: int = 0
    total: int | None = None
    text: str | None = None
    unit: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    done_at: float | None = None
    status: DoneStatus | None = None


class ProgressBoard:
    def __init__(
        self,
        stream: TextIO,
        *,
        bar_factory: Callable[..., Any] | None = None,
        done_ttl_s: float = 1.0,
        mode: Literal["source", "multi"] = "source",
    ) -> None:
        if bar_factory is None:
            from tqdm.auto import tqdm as real_tqdm

            bar_factory = real_tqdm

        self._stream = stream
        self._bar_factory = bar_factory
        self._write = getattr(bar_factory, "write", None)
        self._done_ttl_s = float(done_ttl_s)
        self._mode = str(mode)
        self._lock = threading.RLock()
        self._bars: "OrderedDict[object, Any]" = OrderedDict()
        self._state: dict[object, _TaskState] = {}

    def _slot_key(self, source: str, task: str) -> object:
        if self._mode == "source":
            return source
        if self._mode == "multi":
            return (source, task)
        raise AssertionError(f"unsupported progress mode: {self._mode!r}")

    def _desc(self, source: str, task: str, text: str | None) -> str:
        label = task if text is None else text
        return f"{source}: {label}"

    def _create_bar(self, source: str, state: _TaskState) -> Any:
        position = len(self._bars)
        return self._bar_factory(
            total=state.total,
            desc=self._desc(source, str(state.task), state.text),
            unit=state.unit or "it",
            position=position,
            leave=False,
            dynamic_ncols=True,
            mininterval=0.05,
            smoothing=0.0,
        )

    def _compact_positions_locked(self) -> None:
        if self._mode == "source":
            ordered_items = sorted(self._bars.items(), key=lambda item: str(item[0]))
        else:
            ordered_items = list(self._bars.items())

        for position, (_key, bar) in enumerate(ordered_items):
            if getattr(bar, "position", None) != position:
                clear = getattr(bar, "clear", None)
                if callable(clear):
                    clear()
                try:
                    bar.position = position
                except Exception:
                    pass
                try:
                    bar.pos = position
                except Exception:
                    pass
                refresh = getattr(bar, "refresh", None)
                if callable(refresh):
                    refresh()

    def _require_bar_locked(self, key: object) -> tuple[_TaskState, Any]:
        if key not in self._bars:
            raise KeyError(f"unknown progress task: {key!r}")
        return self._state[key], self._bars[key]

    def _apply_state_to_bar_locked(self, source: str, bar: Any, state: _TaskState, *, reset: bool) -> None:
        if reset:
            reset_fn = getattr(bar, "reset", None)
            if not callable(reset_fn):
                raise RuntimeError(f"bar does not support reset: {type(bar)!r}")
            reset_fn(total=state.total)

        bar.total = state.total
        try:
            bar.unit = state.unit or "it"
        except Exception:
            pass

        set_desc = getattr(bar, "set_description_str", None)
        if callable(set_desc):
            set_desc(self._desc(source, str(state.task), state.text))

        set_postfix = getattr(bar, "set_postfix", None)
        if callable(set_postfix):
            set_postfix({}, refresh=False)

        refresh = getattr(bar, "refresh", None)
        if callable(refresh):
            refresh()

    def _write_line_locked(self, text: str) -> None:
        if self._write is not None:
            try:
                self._write(text, file=self._stream)
            except TypeError:
                self._write(text)
            return

        self._stream.write(text + "\n")
        self._stream.flush()

    def write_line(self, text: str) -> None:
        with self._lock:
            self._write_line_locked(text)

    def _evict_done_locked(self, key: object) -> None:
        if key not in self._bars:
            return

        bar = self._bars[key]
        try:
            bar.leave = False
        except Exception:
            pass

        bar.close()
        del self._bars[key]
        del self._state[key]

    def evict_expired(self) -> None:
        with self._lock:
            now = monotonic()
            expired = [
                key
                for (key, state) in self._state.items()
                if (state.done_at is not None) and ((now - state.done_at) >= self._done_ttl_s)
            ]

            if not expired:
                return

            for key in expired:
                self._evict_done_locked(key)

            self._compact_positions_locked()

    def handle(self, event: ProgressEvent) -> None:
        with self._lock:
            key = self._slot_key(event.source, event.task)

            if event.kind == "start":
                state = self._state.get(key)

                if state is not None:
                    if state.done_at is None:
                        raise RuntimeError(
                            f"progress slot already active for source={event.source!r}: "
                            f"active_task={state.task!r} new_task={event.task!r}"
                        )

                    if (monotonic() - state.done_at) >= self._done_ttl_s:
                        self._evict_done_locked(key)
                        self._compact_positions_locked()
                        state = None

                if state is not None:
                    if self._mode == "multi":
                        self._evict_done_locked(key)
                        self._compact_positions_locked()
                    else:
                        bar = self._bars[key]
                        state = _TaskState(task=event.task, total=event.total, text=event.text, unit=event.unit)
                        self._state[key] = state
                        self._apply_state_to_bar_locked(event.source, bar, state, reset=True)
                        return

                state = _TaskState(task=event.task, total=event.total, text=event.text, unit=event.unit)
                bar = self._create_bar(event.source, state)
                self._state[key] = state
                self._bars[key] = bar
                self._compact_positions_locked()
                return

            state, bar = self._require_bar_locked(key)

            if self._mode == "source" and state.task != event.task:
                raise RuntimeError(
                    f"received progress for non-active task: "
                    f"source={event.source!r} active_task={state.task!r} event_task={event.task!r}"
                )

            if event.kind == "advance":
                if state.done_at is not None:
                    raise RuntimeError(f"cannot advance closed progress task: {key!r}")
                state.completed += event.delta
                bar.update(event.delta)
                return

            if event.kind == "set_completed":
                assert event.completed is not None
                if state.done_at is not None:
                    raise RuntimeError(f"cannot update closed progress task: {key!r}")
                if event.completed < state.completed:
                    reset = getattr(bar, "reset", None)
                    if not callable(reset):
                        raise RuntimeError(f"bar does not support reset: {type(bar)!r}")
                    reset(total=state.total)
                    bar.update(event.completed)
                else:
                    bar.update(event.completed - state.completed)
                state.completed = event.completed
                return

            if event.kind == "set_total":
                assert event.total is not None
                if state.done_at is not None:
                    raise RuntimeError(f"cannot update closed progress task: {key!r}")
                state.total = event.total
                bar.total = event.total
                refresh = getattr(bar, "refresh", None)
                if callable(refresh):
                    refresh()
                return

            if event.kind == "set_text":
                assert event.text is not None
                if state.done_at is not None:
                    raise RuntimeError(f"cannot update closed progress task: {key!r}")
                state.text = event.text
                set_desc = getattr(bar, "set_description_str", None)
                if callable(set_desc):
                    set_desc(self._desc(event.source, event.task, event.text))
                return

            if event.kind == "set_meta":
                assert event.meta is not None
                if state.done_at is not None:
                    raise RuntimeError(f"cannot update closed progress task: {key!r}")
                state.meta.update(event.meta)
                set_postfix = getattr(bar, "set_postfix", None)
                if callable(set_postfix):
                    set_postfix(dict(state.meta), refresh=False)
                return

            if event.kind == "close":
                status = event.status or "ok"
                state.meta["status"] = status
                state.status = status
                state.done_at = monotonic()
                set_postfix = getattr(bar, "set_postfix", None)
                if callable(set_postfix):
                    set_postfix(dict(state.meta), refresh=False)
                refresh = getattr(bar, "refresh", None)
                if callable(refresh):
                    refresh()

                if self._done_ttl_s <= 0.0:
                    self._evict_done_locked(key)
                    self._compact_positions_locked()

                return

            raise AssertionError(f"unsupported progress event kind: {event.kind!r}")

    def close(self) -> None:
        with self._lock:
            for bar in list(self._bars.values()):
                try:
                    bar.leave = False
                except Exception:
                    pass
                bar.close()
            self._bars.clear()
            self._state.clear()
