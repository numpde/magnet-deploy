"""Authorize public failures for G01's determinate processor outcomes.

Copy the complete-table admission from E02's sibling analysis_failure_policy.py
in models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/,
omitting its local-only option. magnet_provider.controller._run_one_lifecycle
selects through analysis_contract.AnalysisFailurePolicy.resolve;
attempt_outcome.prepare_attempt_fail retains that code/message in canonical
terminal bytes for delivery. Bounded interpreter input-problem explanations,
reviewed model rejection and worker-owned execution diagnostics may be forwarded;
provider admission diagnostics are forwarded; result limits use fixed messages.
"""

from enum import StrEnum
from pathlib import Path
import tomllib

from magnet_provider.analysis_contract import (
    AnalysisFailed, AnalysisFailurePolicy, AnalysisFailureRule,
    ReportedFailurePublication,
)


POLICY_PATH = Path(__file__).with_name("analysis_failure_policy.toml")


class FailureKind(StrEnum):
    """The determinate classifications emitted by the G01 processor."""

    PROVIDER_INPUT_REJECTED = "provider_input_rejected"
    REPORTED_INPUT_PROBLEM = "reported_input_problem"
    MODEL_INPUT_REJECTED = "model_input_rejected"
    RUNNER_EXECUTION_FAILED = "runner_execution_failed"
    RESULT_TOO_LARGE = "result_too_large"


def parse_analysis_failure_policy(raw: bytes, /) -> AnalysisFailurePolicy:
    """Require an explicit publication rule for every processor classification."""

    if type(raw) is not bytes:
        raise TypeError("Cannot read G01 failure policy: UTF-8 TOML bytes are required.")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("Cannot read G01 failure policy: valid UTF-8 TOML is required.") from None
    if set(document) != {"failures"} or type(document["failures"]) is not dict:
        raise ValueError("Cannot read G01 failure policy: the document must contain only a [failures] table.")
    failures = document["failures"]
    if set(failures) != {kind.value for kind in FailureKind}:
        raise ValueError("Cannot read G01 failure policy: every processor failure must be covered exactly.")
    return AnalysisFailurePolicy(tuple(_rule(kind, failures[kind.value]) for kind in FailureKind))


def _rule(kind: FailureKind, value: object) -> AnalysisFailureRule:
    """Forward provider admission, interpreter, and model/worker diagnostics."""

    can_forward = kind in (FailureKind.PROVIDER_INPUT_REJECTED, FailureKind.REPORTED_INPUT_PROBLEM, FailureKind.MODEL_INPUT_REJECTED, FailureKind.RUNNER_EXECUTION_FAILED)
    if (
        can_forward
        and type(value) is dict
        and set(value) == {"failure_code", "forward_failure_message"}
        and value["forward_failure_message"] is True
    ):
        return AnalysisFailureRule(kind.value, ReportedFailurePublication(value["failure_code"]))

    if type(value) is not dict or set(value) != {"failure_code", "failure_message"}:
        permitted = "failure_code and failure_message; this failure requires fixed public text"
        if can_forward:
            permitted = "failure_code and failure_message, or failure_code and forward_failure_message=true"
        raise ValueError(
            f"Cannot read G01 failure policy: [failures.{kind.value}] must contain only {permitted}."
        )
    return AnalysisFailureRule(
        kind.value, AnalysisFailed(value["failure_code"], value["failure_message"]),
    )
