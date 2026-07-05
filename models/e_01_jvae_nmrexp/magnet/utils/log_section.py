from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass


@dataclass(slots=True)
class SectionSpan:
    """Success detail for a scoped log section, set from inside the block."""

    _done_detail: str = ""

    @property
    def done_detail(self) -> str:
        return self._done_detail

    def done(self, detail: object) -> None:
        self._done_detail = str(detail)


@dataclass(frozen=True, slots=True)
class SectionLogger:
    """
    Log scoped operation boundaries without changing exception behavior.

    Entering the context logs the operation. A successful exit logs `Done`.
    The body may call `span.done(...)` with a summary computed inside the
    section, avoiding lambdas that close over not-yet-assigned locals.
    Failures log one short marker and then re-raise the original exception.
    """

    logger: logging.Logger

    def debug(self, message: str) -> AbstractContextManager[SectionSpan]:
        return self._section(self.logger.debug, message)

    def info(self, message: str) -> AbstractContextManager[SectionSpan]:
        return self._section(self.logger.info, message)

    def warning(self, message: str) -> AbstractContextManager[SectionSpan]:
        return self._section(self.logger.warning, message)

    def error(self, message: str) -> AbstractContextManager[SectionSpan]:
        return self._section(self.logger.error, message)

    def critical(self, message: str) -> AbstractContextManager[SectionSpan]:
        return self._section(self.logger.critical, message)

    @contextmanager
    def _section(self, emit: Callable[[str], None], message: str) -> Iterator[SectionSpan]:
        span = SectionSpan()
        emit(message)

        try:
            yield span
        except Exception:
            self.logger.warning(f"{message}: Failed.")
            raise

        if span.done_detail:
            emit(f"{message}: Done: {span.done_detail}")
        else:
            emit(f"{message}: Done.")
