from __future__ import annotations

import copy
import logging
import logging.handlers
import multiprocessing as mp
import queue
import sys
import threading
import traceback
from pathlib import Path
from typing import Literal, TextIO

from .events import ListenerStop, ProgressEvent
from .formatters import default_console_formatter, default_file_formatter
from .progress import ProgressBoard, ProgressReporter


class QueueLogHandler(logging.handlers.QueueHandler):
    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        prepared = copy.copy(record)
        prepared.msg = prepared.getMessage()
        prepared.args = None

        if prepared.exc_info:
            prepared.exc_text = logging.Formatter().formatException(prepared.exc_info)
            prepared.exc_info = None

        if prepared.stack_info:
            prepared._twig2_stack_text = prepared.stack_info
            prepared.stack_info = None

        return prepared


def get_logger(name: str = "magnet") -> logging.Logger:
    return logging.getLogger(name)


def _configure_named_loggers(
    *,
    logger_names: tuple[str, ...],
    level: int | None,
    keep_handlers: tuple[logging.Handler, ...] = (),
) -> None:
    for name in logger_names:
        child = logging.getLogger(name)
        for handler in list(child.handlers):
            if handler in keep_handlers:
                continue
            child.removeHandler(handler)
            handler.close()

        child.propagate = True
        if level is not None:
            child.setLevel(level)


def _quiet_named_loggers(
    *,
    quiet_loggers: tuple[str, ...],
    level: int,
) -> None:
    for name in quiet_loggers:
        logging.getLogger(name).setLevel(level)

        prefix = f"{name}."
        for child_name in logging.Logger.manager.loggerDict:
            if child_name.startswith(prefix):
                logging.getLogger(child_name).setLevel(level)


def install_queue_logging(
    queue: object,
    *,
    logger: logging.Logger | None = None,
    level: int | None = None,
    logger_names: tuple[str, ...] = ("magnet",),
    quiet_loggers: tuple[str, ...] = (),
    quiet_level: int = logging.WARNING,
    capture_warnings: bool = True,
) -> QueueLogHandler:
    put = getattr(queue, "put", None)
    if not callable(put):
        raise TypeError("queue must provide put()")

    target = logging.getLogger() if logger is None else logger
    if target is logging.getLogger():
        for existing in list(target.handlers):
            if isinstance(existing, QueueLogHandler) and getattr(existing, "queue", None) is queue:
                continue
            target.removeHandler(existing)
            existing.close()
    else:
        for existing in list(target.handlers):
            if isinstance(existing, QueueLogHandler) and getattr(existing, "queue", None) is not queue:
                target.removeHandler(existing)
                existing.close()

    for existing in target.handlers:
        if isinstance(existing, QueueLogHandler) and getattr(existing, "queue", None) is queue:
            if level is not None:
                existing.setLevel(level)
                target.setLevel(level)
            _configure_named_loggers(logger_names=logger_names, level=level, keep_handlers=(existing,))
            _quiet_named_loggers(quiet_loggers=quiet_loggers, level=int(quiet_level))
            return existing

    handler = QueueLogHandler(queue)
    if level is not None:
        handler.setLevel(level)
        target.setLevel(level)

    target.addHandler(handler)
    _configure_named_loggers(logger_names=logger_names, level=level, keep_handlers=(handler,))
    _quiet_named_loggers(quiet_loggers=quiet_loggers, level=int(quiet_level))

    if capture_warnings:
        logging.captureWarnings(True)
        warnings_logger = logging.getLogger("py.warnings")
        warnings_logger.propagate = True

    return handler


def configure_worker(
    queue: object,
    *,
    level: int = logging.INFO,
    process_name: str | None = None,
    logger: logging.Logger | None = None,
    logger_names: tuple[str, ...] = ("magnet",),
    quiet_loggers: tuple[str, ...] = (),
    quiet_level: int = logging.WARNING,
    capture_warnings: bool = True,
) -> QueueLogHandler:
    if process_name is not None:
        mp.current_process().name = process_name

    return install_queue_logging(
        queue,
        logger=logger,
        level=level,
        logger_names=logger_names,
        quiet_loggers=quiet_loggers,
        quiet_level=quiet_level,
        capture_warnings=capture_warnings,
    )


class HostSession:
    def __init__(
        self,
        *,
        level: int = logging.INFO,
        console_level: int | None = None,
        file_level: int | None = None,
        context: mp.context.BaseContext | None = None,
        console_stream: TextIO | None = None,
        log_path: str | Path | None = None,
        console_formatter: logging.Formatter | None = None,
        console_formatter_style: str = "line",
        file_formatter: logging.Formatter | None = None,
        progress_factory=None,
        done_ttl_s: float = 1.0,
        listener_poll_s: float = 0.05,
        progress_mode: Literal["source", "multi"] = "source",
    ) -> None:
        self.level = int(level)
        self.console_level = self.level if console_level is None else int(console_level)
        self.file_level = self.level if file_level is None else int(file_level)
        self._context = mp.get_context("spawn") if context is None else context
        self._queue = self._context.Queue()
        self._owns_queue = True
        self._console_stream = sys.stderr if console_stream is None else console_stream
        self._console_formatter = console_formatter or default_console_formatter(
            self._console_stream,
            style=console_formatter_style,
        )
        self._file_formatter = file_formatter or default_file_formatter()
        self._board = ProgressBoard(
            self._console_stream,
            bar_factory=progress_factory,
            done_ttl_s=done_ttl_s,
            mode=progress_mode,
        )
        self._listener_poll_s = float(listener_poll_s)
        self._log_path = Path(log_path).expanduser().resolve() if log_path is not None else None
        self._file_stream: TextIO | None = None
        self._listener: threading.Thread | None = None
        self._stop = ListenerStop()
        self._listener_error: BaseException | None = None
        self._listener_traceback: str | None = None
        self._installed_handlers: list[tuple[logging.Logger, logging.Handler]] = []

    @property
    def queue(self):
        return self._queue

    def start(self) -> "HostSession":
        if self._listener is not None:
            self.check_healthy()
            return self

        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._file_stream = self._log_path.open("a", encoding="utf-8")

        self._listener = threading.Thread(
            target=self._run_listener,
            name="twig2-listener",
            daemon=True,
        )
        self._listener.start()
        return self

    def install(
        self,
        *,
        logger: logging.Logger | None = None,
        level: int | None = None,
        logger_names: tuple[str, ...] = ("magnet",),
        quiet_loggers: tuple[str, ...] = (),
        quiet_level: int = logging.WARNING,
        capture_warnings: bool = True,
    ) -> logging.Handler:
        self.start()
        target = logging.getLogger() if logger is None else logger
        # The queue must receive anything that either sink may want to show.
        effective_level = min(self.console_level, self.file_level) if level is None else int(level)
        handler = install_queue_logging(
            self._queue,
            logger=target,
            level=effective_level,
            logger_names=logger_names,
            quiet_loggers=quiet_loggers,
            quiet_level=quiet_level,
            capture_warnings=capture_warnings,
        )
        if not any(existing is handler for (_, existing) in self._installed_handlers):
            self._installed_handlers.append((target, handler))
        return handler

    def reporter(self, source: str, *, throttle_s: float = 0.1) -> ProgressReporter:
        self.start()
        return ProgressReporter(self._queue.put, source=source, throttle_s=throttle_s)

    def check_healthy(self) -> None:
        if self._listener_error is not None:
            message = "twig2 listener failed"
            if self._listener_traceback:
                message += "\n" + self._listener_traceback
            raise RuntimeError(message) from self._listener_error

    def stop(self, *, timeout: float = 5.0) -> None:
        if self._listener is None:
            return

        # Detach queue handlers before stopping the listener so shutdown cannot enqueue
        # fresh log records behind the stop sentinel.
        for (target, handler) in self._installed_handlers:
            if handler in target.handlers:
                target.removeHandler(handler)
            handler.close()
        self._installed_handlers.clear()

        self._queue.put(self._stop)
        self._listener.join(timeout=timeout)
        if self._listener.is_alive():
            raise RuntimeError("twig2 listener thread did not stop")

        self._listener = None
        self.check_healthy()

        if self._owns_queue:
            # Logging is best-effort here: avoid hanging process shutdown on a queue
            # feeder thread once the listener is gone.
            self._queue.cancel_join_thread()
            self._queue.close()

    def _run_listener(self) -> None:
        try:
            while True:
                try:
                    item = self._queue.get(timeout=self._listener_poll_s)
                except queue.Empty:
                    self._board.evict_expired()
                    continue

                if isinstance(item, ListenerStop):
                    break

                if isinstance(item, logging.LogRecord):
                    self._handle_record(item)
                    continue

                if isinstance(item, ProgressEvent):
                    self._board.handle(item)
                    continue

                raise TypeError(f"unsupported queue item: {type(item)!r}")
        except BaseException as exc:
            self._listener_error = exc
            self._listener_traceback = traceback.format_exc()
        finally:
            self._board.evict_expired()
            self._board.close()
            if self._file_stream is not None:
                self._file_stream.flush()
                self._file_stream.close()
                self._file_stream = None

    def _handle_record(self, record: logging.LogRecord) -> None:
        if record.levelno >= self.console_level:
            console_line = self._console_formatter.format(record)
            self._board.write_line(console_line)

        if (self._file_stream is not None) and (record.levelno >= self.file_level):
            file_line = self._file_formatter.format(record)
            self._file_stream.write(file_line + "\n")
            self._file_stream.flush()

    def __enter__(self) -> "HostSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False
