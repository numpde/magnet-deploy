"""Parse the embedded fixture's classified-failure publication policy."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
import tomllib

from magnet_provider.analysis_contract import (
    AnalysisFailed,
    AnalysisFailurePolicy,
    AnalysisFailureRule,
)


POLICY_PATH = Path(__file__).with_name("analysis_failure_policy.toml")


class EmbeddedFixtureFailureKind(StrEnum):
    """Every determinate failure the embedded fixture may report."""

    BLANK_INPUT = "blank_input"


def parse_embedded_fixture_analysis_failure_policy(
    raw: bytes,
    /,
) -> AnalysisFailurePolicy:
    """Return the complete policy or reject ambiguous publication rules."""

    if type(raw) is not bytes:
        raise ValueError("embedded analysis failure policy must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError(
            "embedded analysis failure policy is not valid TOML"
        ) from None
    if type(document) is not dict or set(document) != {"failures"}:
        raise ValueError(
            "embedded analysis failure policy must contain only [failures]"
        )
    failures = document["failures"]
    if type(failures) is not dict:
        raise ValueError(
            "embedded analysis failure policy [failures] must be a table"
        )
    expected = {kind.value for kind in EmbeddedFixtureFailureKind}
    if set(failures) != expected:
        raise ValueError(
            "embedded analysis failure policy must cover every fixture failure"
        )

    kind = EmbeddedFixtureFailureKind.BLANK_INPUT
    value = failures[kind.value]
    if (
        type(value) is not dict
        or set(value)
        != {"submit_failure_to_api", "failure_code", "failure_message"}
        or value["submit_failure_to_api"] is not True
    ):
        raise ValueError(
            "embedded analysis failure policy publication rule is invalid"
        )
    try:
        publication = AnalysisFailed(
            value["failure_code"],
            value["failure_message"],
        )
    except ValueError:
        raise ValueError(
            "embedded analysis failure policy publication values are invalid"
        ) from None
    return AnalysisFailurePolicy(
        (AnalysisFailureRule(kind.value, publication),)
    )
