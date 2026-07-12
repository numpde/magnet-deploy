"""Deterministic JSON bytes for signed and fingerprinted provider facts."""

from __future__ import annotations

import json
from typing import TypeAlias


JsonScalar: TypeAlias = None | bool | int | str
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]


class CanonicalJsonTypeError(TypeError):
    """A Python value is outside the provider's closed JSON domain."""


class CanonicalJsonValueError(ValueError):
    """A structurally supported value cannot be represented as UTF-8 JSON."""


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
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise CanonicalJsonValueError(
            f"{path} contains text that is not valid UTF-8 scalar data"
        ) from exc
