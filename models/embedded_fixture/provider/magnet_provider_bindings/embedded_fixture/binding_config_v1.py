"""Parse the independently versioned embedded-fixture binding document."""

from __future__ import annotations

from dataclasses import dataclass
import tomllib


SCHEMA_ID = "magnet.provider.binding.embedded_fixture.config.v1"
MAXIMUM_DOCUMENT_BYTES = 2 * 1024
_MAXIMUM_RESULT_TEXT_BYTES = 256
_FIELDS = frozenset({"schema_id", "result_text"})


@dataclass(frozen=True, slots=True)
class EmbeddedFixtureBindingConfig:
    result_text: str

    def __post_init__(self) -> None:
        _require_result_text(self.result_text)


def parse_embedded_fixture_binding_config_v1(
    raw: bytes,
    /,
) -> EmbeddedFixtureBindingConfig:
    if type(raw) is not bytes:
        raise ValueError("embedded fixture binding configuration must be bytes")
    if len(raw) > MAXIMUM_DOCUMENT_BYTES:
        raise ValueError("embedded fixture binding configuration is too large")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError(
            "embedded fixture binding configuration is not valid TOML"
        ) from None
    if set(document) != _FIELDS:
        raise ValueError("embedded fixture binding configuration has invalid fields")
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError(
            "embedded fixture binding configuration schema_id is not supported"
        )
    return EmbeddedFixtureBindingConfig(result_text=document["result_text"])


def _require_result_text(value: object) -> None:
    if type(value) is not str or not value:
        raise ValueError("embedded fixture result_text must be a nonempty string")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError("embedded fixture result_text must be UTF-8") from None
    if len(encoded) > _MAXIMUM_RESULT_TEXT_BYTES:
        raise ValueError("embedded fixture result_text is too large")
