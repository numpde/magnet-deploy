"""Deterministic JSON bytes for signed and fingerprinted provider facts."""

from __future__ import annotations

import json
from typing import TypeAlias, cast


JsonScalar: TypeAlias = None | bool | int | str
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]


class CanonicalJsonTypeError(TypeError):
    """A Python value is outside the provider's closed JSON domain."""


class CanonicalJsonValueError(ValueError):
    """A structurally supported value cannot be represented as UTF-8 JSON."""


class CanonicalJsonDecodeError(ValueError):
    """Untrusted bytes are not the provider's canonical JSON form."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"canonical JSON decode failed: {reason}")


def canonical_json_bytes(value: JsonValue) -> bytes:
    """Return the provider's compact, sorted, UTF-8 JSON representation.

    Scientific decimals deliberately travel as strings. Rejecting all floats
    here prevents binary or exponent spellings from entering identities before
    a contract-specific validator can own their meaning.
    """

    try:
        _validate(value, path="$", active_container_ids=set())
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except RecursionError as exc:
        raise CanonicalJsonValueError("JSON value exceeds encoder recursion capacity") from exc
    except CanonicalJsonValueError:
        raise
    except ValueError as exc:
        # Python may reject otherwise valid integers above its configured digit
        # conversion capacity. Do not leak interpreter-specific exceptions.
        raise CanonicalJsonValueError("JSON value cannot be encoded canonically") from exc


def parse_canonical_json_bytes(value: bytes) -> JsonValue:
    """Parse exact canonical bytes without accepting equivalent spellings.

    Raw byte size and schema shape belong to the calling contract. This layer
    owns syntax ambiguity: duplicate names, fractional/non-finite numbers,
    alternate escaping, whitespace, and noncanonical key order are rejected.
    """

    if type(value) is not bytes:
        value = b""
        raise CanonicalJsonDecodeError("input_type")
    try:
        text = value.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        text = None
    if text is None:
        value = b""
        raise CanonicalJsonDecodeError("invalid_utf8")

    parse_reason: str | None = None
    parsed: object = None
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_float=_reject_fractional_number,
            parse_int=_parse_integer,
            parse_constant=_reject_non_finite_number,
        )
    except _RejectedJsonToken as exc:
        parse_reason = exc.reason
    except RecursionError:
        parse_reason = "excessive_nesting"
    except json.JSONDecodeError:
        parse_reason = "invalid_json"
    if parse_reason is not None:
        value = b""
        text = ""
        parsed = None
        raise CanonicalJsonDecodeError(parse_reason)

    validation_reason: str | None = None
    try:
        _validate(parsed, path="$", active_container_ids=set())
        rendered = canonical_json_bytes(parsed)
    except RecursionError:
        validation_reason = "excessive_nesting"
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        validation_reason = "unsupported_value"
    if validation_reason is not None:
        rendered = b""
        value = b""
        text = ""
        parsed = None
        raise CanonicalJsonDecodeError(validation_reason)
    if rendered != value:
        value = b""
        text = ""
        parsed = None
        rendered = b""
        raise CanonicalJsonDecodeError("noncanonical_bytes")
    return cast(JsonValue, parsed)


class _RejectedJsonToken(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            # Object names may contain private input; expose only the reason.
            raise _RejectedJsonToken("duplicate_key")
        value[key] = item
    return value


def _reject_fractional_number(_value: str) -> None:
    raise _RejectedJsonToken("fractional_number")


def _reject_non_finite_number(_value: str) -> None:
    raise _RejectedJsonToken("non_finite_number")


def _parse_integer(value: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise _RejectedJsonToken("integer_capacity") from exc


def _validate(value: object, *, path: str, active_container_ids: set[int]) -> None:
    value_type = type(value)
    if value is None or value_type is bool or value_type is int:
        return
    if value_type is str:
        _require_utf8_scalar_text(value, path=path)
        return
    if value_type is list:
        _enter_container(value, path=path, active_container_ids=active_container_ids)
        try:
            for index, item in enumerate(value):
                _validate(
                    item,
                    path=f"{path}[{index}]",
                    active_container_ids=active_container_ids,
                )
        finally:
            active_container_ids.remove(id(value))
        return
    if value_type is dict:
        _enter_container(value, path=path, active_container_ids=active_container_ids)
        try:
            for member_index, (key, item) in enumerate(value.items()):
                if type(key) is not str:
                    raise CanonicalJsonTypeError(
                        f"{path} object key must be exact str, got {type(key).__name__}"
                    )
                _require_utf8_scalar_text(key, path=f"{path}.<key>")
                _validate(
                    item,
                    # Object names can contain private input. An ordinal retains
                    # structural context without echoing caller-controlled text.
                    path=f"{path}[<member:{member_index}>]",
                    active_container_ids=active_container_ids,
                )
        finally:
            active_container_ids.remove(id(value))
        return
    raise CanonicalJsonTypeError(
        f"{path} must be an exact JSON value, got {value_type.__name__}"
    )


def _enter_container(
    value: object,
    *,
    path: str,
    active_container_ids: set[int],
) -> None:
    identity = id(value)
    if identity in active_container_ids:
        raise CanonicalJsonValueError(f"{path} contains a container cycle")
    active_container_ids.add(identity)


def _require_utf8_scalar_text(value: str, *, path: str) -> None:
    invalid = False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        invalid = True
    if invalid:
        value = ""
        raise CanonicalJsonValueError(
            f"{path} contains text that is not valid UTF-8 scalar data"
        )
