"""Select public result fields without changing retained scientific values."""

from enum import StrEnum


class ResultVerbosity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    MAX = "max"


def result_fields(document, verbosity: ResultVerbosity, *, low, medium=()):
    """Select cumulative owned fields; max preserves the complete document."""

    if verbosity is ResultVerbosity.MAX:
        return document
    fields = low + medium if verbosity is ResultVerbosity.MEDIUM else low
    return {name: document[name] for name in fields}
