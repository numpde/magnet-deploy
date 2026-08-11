"""Explain changes between two rendered provider-contract projections."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import TextIO


_LIMIT_FIELDS = frozenset(
    {
        "exclusiveMaximum",
        "exclusiveMinimum",
        "maxItems",
        "maxLength",
        "maxProperties",
        "maximum",
        "minItems",
        "minLength",
        "minProperties",
        "minimum",
        "max_query_bytes",
        "max_response_body_bytes",
    }
)
_CATEGORY_ORDER = ("routes", "schemas", "enums", "limits", "descriptions")


def report_projection_delta(
    base_root: Path,
    candidate_root: Path,
    /,
    *,
    output: TextIO,
) -> None:
    """Write a deterministic report without deciding compatibility."""

    base_contract, base_revision, base_routes, base_schemas = _load_projection(
        base_root
    )
    (
        candidate_contract,
        candidate_revision,
        candidate_routes,
        candidate_schemas,
    ) = _load_projection(candidate_root)
    if base_contract != candidate_contract:
        raise ValueError("projections use different provider HTTP contract identities")
    changes: dict[str, list[tuple[str, str, str, str]]] = {
        category: [] for category in _CATEGORY_ORDER
    }

    _compare_documents(
        category="routes",
        base=base_routes,
        candidate=candidate_routes,
        changes=changes,
    )
    _compare_documents(
        category="schemas",
        base=base_schemas,
        candidate=candidate_schemas,
        changes=changes,
    )

    output.write("Provider contract projection delta\n")
    output.write(f"base:      {base_revision}\n")
    output.write(f"candidate: {candidate_revision}\n")
    for category in _CATEGORY_ORDER:
        category_changes = sorted(changes[category])
        if not category_changes:
            continue
        output.write(
            f"\n{category.removesuffix('s')} changes ({len(category_changes)})\n"
        )
        for identity, pointer, before, after in category_changes:
            output.write(f"  {identity} {pointer}\n")
            output.write(f"    {before} -> {after}\n")
    output.write(
        "\nsummary: "
        + " ".join(
            f"{category}={len(changes[category])}"
            for category in _CATEGORY_ORDER
        )
        + "\n"
    )


def _load_projection(
    root: Path,
) -> tuple[str, str, dict[str, object], dict[str, object]]:
    manifest = _load_json(root / "manifest.json")
    if (
        type(manifest) is not dict
        or type(manifest.get("provider_http_contract_id")) is not str
        or type(manifest.get("source_revision")) is not str
    ):
        raise ValueError("projection manifest has no contract identity and source revision")
    try:
        routes = _load_documents(
            root,
            manifest["route_facts"],
            identity_field="route_name",
        )
        schemas = _load_documents(
            root,
            manifest["schemas"],
            identity_field="schema_id",
        )
    except (KeyError, TypeError) as error:
        raise ValueError("projection manifest inventory is malformed") from error
    return (
        manifest["provider_http_contract_id"],
        manifest["source_revision"],
        routes,
        schemas,
    )


def _load_documents(
    root: Path,
    inventory: list[object],
    *,
    identity_field: str,
) -> dict[str, object]:
    documents: dict[str, object] = {}
    for entry in inventory:
        identity = entry[identity_field]
        document = _load_json(root / entry["local_path"])
        if identity in documents:
            raise ValueError("projection manifest repeats an identity")
        documents[identity] = document
    if not documents:
        raise ValueError("projection manifest inventory is empty")
    return documents


def _load_json(path: Path) -> object:
    with path.open("r", encoding="utf-8") as stream:
        return json.load(stream)


def _compare_documents(
    *,
    category: str,
    base: dict[str, object],
    candidate: dict[str, object],
    changes: dict[str, list[tuple[str, str, str, str]]],
) -> None:
    for identity in sorted(base.keys() | candidate.keys()):
        if identity not in base:
            changes[category].append((identity, "/", "absent", "added"))
        elif identity not in candidate:
            changes[category].append((identity, "/", "present", "removed"))
        else:
            _compare_value(
                default_category=category,
                identity=identity,
                pointer="",
                base=base[identity],
                candidate=candidate[identity],
                changes=changes,
            )


def _compare_value(
    *,
    default_category: str,
    identity: str,
    pointer: str,
    base: object,
    candidate: object,
    changes: dict[str, list[tuple[str, str, str, str]]],
) -> None:
    if type(base) is dict and type(candidate) is dict:
        for key in sorted(base.keys() | candidate.keys()):
            child_pointer = f"{pointer}/{_escape_pointer(key)}"
            if key not in base:
                _record_change(
                    default_category=default_category,
                    identity=identity,
                    pointer=child_pointer,
                    base="absent",
                    candidate=_json(candidate[key]),
                    changes=changes,
                )
            elif key not in candidate:
                _record_change(
                    default_category=default_category,
                    identity=identity,
                    pointer=child_pointer,
                    base=_json(base[key]),
                    candidate="removed",
                    changes=changes,
                )
            else:
                _compare_value(
                    default_category=default_category,
                    identity=identity,
                    pointer=child_pointer,
                    base=base[key],
                    candidate=candidate[key],
                    changes=changes,
                )
        return
    if pointer.endswith("/enum") and type(base) is list and type(candidate) is list:
        before = {_json(value) for value in base}
        after = {_json(value) for value in candidate}
        for value in sorted(before - after):
            changes["enums"].append((identity, pointer, value, "removed"))
        for value in sorted(after - before):
            changes["enums"].append((identity, pointer, "absent", value))
        return
    if base != candidate or type(base) is not type(candidate):
        _record_change(
            default_category=default_category,
            identity=identity,
            pointer=pointer or "/",
            base=_json(base),
            candidate=_json(candidate),
            changes=changes,
        )


def _record_change(
    *,
    default_category: str,
    identity: str,
    pointer: str,
    base: str,
    candidate: str,
    changes: dict[str, list[tuple[str, str, str, str]]],
) -> None:
    field = pointer.rsplit("/", 1)[-1]
    if field == "enum":
        category = "enums"
    elif field == "description":
        category = "descriptions"
    elif field in _LIMIT_FIELDS:
        category = "limits"
    else:
        category = default_category
    changes[category].append((identity, pointer, base, candidate))


def _escape_pointer(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    args = parser.parse_args()
    try:
        report_projection_delta(args.base, args.candidate, output=sys.stdout)
    except (OSError, ValueError) as error:
        print(f"Cannot compare provider contract projections: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
