"""Parse E01's classified-failure publication policy."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
import tomllib

from magnet_provider.analysis_contract import (
    AnalysisFailed,
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    ReportedFailurePublication,
)


POLICY_PATH = Path(__file__).with_name("analysis_failure_policy.toml")


class E01FailureKind(StrEnum):
    """Every determinate failure the E01 processor may report."""

    PROVIDER_INPUT_REJECTED = "provider_input_rejected"
    REPORTED_INPUT_PROBLEM = "reported_input_problem"
    MODEL_INPUT_REJECTED = "model_input_rejected"
    INTERPRETATION_EXHAUSTED = "interpretation_exhausted"
    RUNNER_REQUEST_REJECTED = "runner_request_rejected"
    RUNNER_EXECUTION_FAILED = "runner_execution_failed"
    RESULT_TOO_LARGE = "result_too_large"


def parse_e01_analysis_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    """Return the complete E01 policy or reject ambiguous publication rules."""

    if type(raw) is not bytes:
        raise ValueError("analysis failure policy must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("analysis failure policy is not valid TOML") from None
    if type(document) is not dict or set(document) != {"failures"}:
        raise ValueError("analysis failure policy must contain only [failures]")
    failures = document["failures"]
    if type(failures) is not dict:
        raise ValueError("analysis failure policy [failures] must be a table")
    expected = {kind.value for kind in E01FailureKind}
    if set(failures) != expected:
        raise ValueError("analysis failure policy must cover every failure")

    return AnalysisFailurePolicy(
        tuple(
            _parse_rule(kind, failures[kind.value])
            for kind in E01FailureKind
        )
    )


def _parse_rule(kind: E01FailureKind, value: object) -> AnalysisFailureRule:
    if (
        type(value) is not dict
        or type(value.get("submit_failure_to_api")) is not bool
    ):
        raise ValueError(f"analysis failure policy [{kind.value}] is invalid")
    if value["submit_failure_to_api"] is False:
        if set(value) != {"submit_failure_to_api"}:
            raise ValueError(f"local analysis failure [{kind.value}] has public fields")
        return AnalysisFailureRule(kind.value, None)

    fixed_fields = {"submit_failure_to_api", "failure_code", "failure_message"}
    forwarded_fields = {
        "submit_failure_to_api",
        "failure_code",
        "forward_failure_message",
    }
    fields = set(value)
    if fields == fixed_fields:
        return AnalysisFailureRule(
            kind.value,
            AnalysisFailed(
                value["failure_code"],
                value["failure_message"],
            ),
        )
    if fields == forwarded_fields and value["forward_failure_message"] is True:
        return AnalysisFailureRule(
            kind.value,
            ReportedFailurePublication(value["failure_code"]),
        )
    raise ValueError(f"terminal analysis failure [{kind.value}] is invalid")
