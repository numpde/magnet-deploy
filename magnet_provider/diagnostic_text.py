"""Render endpoint and worker explanations without exposing credential text."""

import json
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
