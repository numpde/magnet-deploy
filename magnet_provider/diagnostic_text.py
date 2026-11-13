"""Render endpoint and worker explanations without exposing credential text."""

import json
import re
from collections import deque

from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS


def core_failure_diagnostic(
    error: BaseException, *, maximum_chars: int = 8192, secrets: tuple[str, ...] = (),
) -> str:
    """Render core-owned failure facts without private response or cause text."""
    from provider_core.api import ApiFailure
    from provider_core.api_config import ApiConfigurationRejected
    from provider_core.chat_errors import ChatFailed
    from provider_core.delivery_client import DeliveryRejected, DeliveryUnavailable
    from provider_core.delivery_ipc import DeliveryRequestRejected
    from provider_core.delivery_store import DeliveryConflict, DeliveryFull, DeliveryStorageFailed
    from provider_core.diagnostics import failure_evidence
    from provider_core.failure_projection import owned_details
    from provider_core.interpreter import InterpretationFailed
    from provider_core.transport import ExchangeFailed, HttpResponse
    from magnet_provider.analysis_implementation import ScientificRetryPolicyError
    from magnet_provider.interpreter import InterpreterEnvelopeError, InterpreterUnavailable, InterpreterUnavailableReason
    from magnet_provider.runner_session import RunnerExecutionFailed, RunnerPriorFailure, ScientificRetryRequiresCpu

    admitted_details = {
        ApiFailure, ApiConfigurationRejected, ExchangeFailed,
        DeliveryRejected, DeliveryUnavailable, DeliveryRequestRejected,
        DeliveryConflict, DeliveryFull, DeliveryStorageFailed,
    }

    def describe_owner(current, _text, _window):
        # Other core projections can contain scientific input or model replies.
        if type(current) in (ScientificRetryPolicyError, RunnerPriorFailure, ScientificRetryRequiresCpu):
            return {"message": str(current)}
        if type(current) is InterpreterEnvelopeError:
            flags = (current.value_present, current.verbosity_present, current.extra_fields_present)
            if all(type(flag) is bool for flag in flags):
                value = "present" if flags[0] else "missing"
                verbosity = "present" if flags[1] else "missing"
                extra = "present" if flags[2] else "absent"
                return {"message": f"Interpretation envelope: value {value}; verbosity {verbosity}; extra fields {extra}."}
            return {}
        if type(current) is InterpreterUnavailable:
            details = {}
            if type(current.reason) is InterpreterUnavailableReason:
                details["reason"] = current.reason.value
            if type(current.attempted_configuration_ids) is tuple:
                details["attempted_endpoint_count"] = len(current.attempted_configuration_ids)
            return details
        if type(current) is InterpretationFailed:
            details = {"message": "No interpreter model produced an accepted interpretation."}
            if type(current.failures) is tuple:
                details["model_failure_count"] = len(current.failures)
            if type(current.correction_failures) is tuple:
                details["correction_failure_count"] = len(current.correction_failures)
            return details
        if type(current) is RunnerExecutionFailed:
            return {"message": str(current), "runner_diagnostic": _window(current.diagnostic)}
        if type(current) is ChatFailed:
            details = {}
            if type(current.reason) is str and current.reason in {
                "retirement_unconfirmed", "request_limit", "request_cancelled",
                "exchange_failed", "http_status", "completion_limit", "invalid_response", "model_deadline",
            }:
                details["reason"] = current.reason
            if (type(current.response) is HttpResponse and type(current.response.status) is int
                    and 100 <= current.response.status <= 599):
                details["status"] = current.response.status
            return details
        details = owned_details(current) if type(current) in admitted_details else {}
        if type(current) is ApiFailure and current.retry_after_seconds is not None:
            details["retry_after_seconds"] = current.retry_after_seconds
        return details

    return diagnostic_text(
        json.dumps(failure_evidence(error, secrets=secrets, describe_owner=describe_owner), ensure_ascii=True),
        maximum_chars=maximum_chars,
    )


_CREDENTIAL = re.compile(
    r"(?i)\b(?:Bearer|Basic)\s+[^\s\"'<>;,]+|\bsk-[A-Za-z0-9_.-]+"
)
_SECRET_FIELD = re.compile(
    r"(?i)\b(password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"token|authorization|signature|sig|x-amz-signature|x-amz-credential|"
    r"session[_-]?cookie|cookie|set-cookie)"
    r"([\"']?\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*(?:\"|\Z)|"
    r"'(?:\\.|[^'\\])*(?:'|\Z)|[^\s,;&]+)"
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_COOKIE = re.compile(r"(?im)\b(?:cookie|set-cookie)\s*:\s*[^\r\n]*")
_URL_CREDENTIAL = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@")


def diagnostic_text(
    value: str, /, *, secrets: tuple[str, ...] = (),
    maximum_chars: int = MAX_FAILURE_MESSAGE_CHARS,
) -> str:
    """Redact known credentials before escaping controls and limiting display.

    Recognizable credential forms cover unconfigured secrets in explanations;
    they cannot guarantee detection of every arbitrary secret. Callers that own
    configured credentials must pass those exact values. Callers own which
    text is appropriate for their receiving surface; no arbitrary object is
    rendered here.
    """

    spellings = set()
    for secret in secrets:
        if not secret:
            continue
        encoded = {secret, repr(secret)[1:-1]}
        # Tool arguments can be JSON text inside an assistant JSON document.
        for _ in range(2):
            encoded |= {
                json.dumps(item, ensure_ascii=ascii_only)[1:-1]
                for item in encoded for ascii_only in (False, True)
            }
        spellings.update(encoded)
    for secret in sorted(spellings, key=len, reverse=True):
        value = value.replace(secret, "[redacted]")
    value = _PRIVATE_KEY.sub("[redacted private key]", value)
    value = _COOKIE.sub("[redacted cookie]", value)
    value = _URL_CREDENTIAL.sub(r"\1[redacted]@", value)
    value = _CREDENTIAL.sub("[redacted]", value)
    value = _SECRET_FIELD.sub(r"\1\2[redacted]", value)
    value = "".join(
        character if character.isprintable() else f"\\u{ord(character):04x}"
        for character in value
    )
    if len(value) <= maximum_chars:
        return value
    suffix = "... [truncated]"[:maximum_chars]
    return value[:maximum_chars - len(suffix)] + suffix


def exception_diagnostic(
    error: BaseException, /, *, secrets: tuple[str, ...] = (),
    maximum_chars: int = MAX_FAILURE_MESSAGE_CHARS,
    include_messages: bool = True,
) -> str:
    """Describe bounded causes and groups, with message-free private-input locations.

    Startup uses include_messages=False because arbitrary parser exceptions
    may quote private configuration not covered by the redaction patterns.
    That mode never calls exception __str__, reads locals or source lines, or
    emits file paths. Module/function identifiers locate the failure.
    """

    parts: list[str] = []
    seen: set[int] = set()
    maximum_nodes = 16
    pending = [("", error)]
    omitted_members = False
    while pending and len(seen) < maximum_nodes:
        relation, current = pending.pop()
        parts.append(relation)
        if id(current) in seen:
            parts.append("[cause chain truncated or cyclic]")
            continue
        seen.add(id(current))
        if include_messages:
            try:
                message = str(current)
            except Exception:
                message = "[exception explanation unavailable]"
            parts.append(f"{type(current).__name__}: {message}")
        else:
            locations: deque[str] = deque(maxlen=4)
            trace = current.__traceback__
            while trace is not None:
                module = trace.tb_frame.f_globals.get("__name__")
                function = trace.tb_frame.f_code.co_name
                # Code identifiers locate the failure without co_filename,
                # which can contain a private operator pathname.
                if (
                    type(module) is str
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,159}", module)
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}|<module>", function)
                ):
                    locations.append(f"{module}.{function}:{trace.tb_lineno}")
                trace = trace.tb_next
            name = type(current).__name__
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) is None:
                name = "Exception"
            location = (
                " at " + " -> ".join(locations)
                if locations else " (no code location available)"
            )
            parts.append(name + location)
        if isinstance(current, BaseExceptionGroup):
            # Read the built-in tuple without invoking a subclass's renderer.
            members = BaseExceptionGroup.exceptions.__get__(current)
            omitted_members |= len(members) > maximum_nodes
            for member in reversed(members[:maximum_nodes]):
                pending.append(("; group member: ", member))
        # The original causal chain keeps priority over additional group members.
        if current.__cause__ is not None:
            pending.append(("; caused by ", current.__cause__))
        elif current.__context__ is not None and not current.__suppress_context__:
            pending.append(("; while handling ", current.__context__))
    if pending or omitted_members:
        parts.append(pending[-1][0] if pending else "; ")
        parts.append("[cause chain truncated or cyclic]")
    return diagnostic_text("".join(parts), secrets=secrets, maximum_chars=maximum_chars)
