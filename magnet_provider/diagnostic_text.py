"""Render endpoint and worker explanations without exposing credential text."""

import re

from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS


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
    configured credentials must pass those exact values. No input payload or
    arbitrary object is rendered here.
    """

    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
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
) -> str:
    """Describe actual messages and cause relationships without request objects."""

    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 16:
        seen.add(id(current))
        try:
            message = str(current)
        except Exception:
            message = "[exception explanation unavailable]"
        parts.append(f"{type(current).__name__}: {message}")
        if current.__cause__ is not None:
            parts.append("; caused by ")
            current = current.__cause__
        elif current.__context__ is not None and not current.__suppress_context__:
            parts.append("; while handling ")
            current = current.__context__
        else:
            current = None
    if current is not None:
        parts.append("[cause chain truncated or cyclic]")
    return diagnostic_text("".join(parts), secrets=secrets, maximum_chars=maximum_chars)
