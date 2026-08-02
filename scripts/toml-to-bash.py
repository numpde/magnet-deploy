"""Read typed TOML values for a Bash caller without evaluating shell code."""

from pathlib import Path
import sys
import tomllib


def _select(path: Path, keys: list[str]) -> object:
    with path.open("rb") as stream:
        selected: object = tomllib.load(stream)
    for key in keys:
        if not isinstance(selected, dict):
            raise TypeError("the selected parent is not a table")
        selected = selected[key]
    return selected


def _strings(mode: str, selected: object) -> tuple[str, ...]:
    if mode == "keys" and isinstance(selected, dict):
        values = tuple(sorted(selected))
        if any(not value for value in values):
            raise ValueError("keys cannot represent empty table keys")
        return values
    if mode == "string" and isinstance(selected, str):
        return (selected,)
    if mode != "strings" or type(selected) is not list:
        raise TypeError(f"{mode} selected an incompatible TOML value")
    if not all(isinstance(value, str) for value in selected):
        raise TypeError("strings requires an array of strings")
    if any(not value for value in selected):
        raise ValueError("strings cannot represent empty array items")
    return tuple(selected)


def _render(values: tuple[str, ...]) -> None:
    if any(any(mark in value for mark in "\0\r\n") for value in values):
        raise ValueError("selected strings cannot be represented as Bash lines")
    if values:
        print(*values, sep="\n")


def _run(mode: str, path: str, arguments: list[str]) -> None:
    _render(_strings(mode, _select(Path(path), arguments)))


def main() -> int:
    if len(sys.argv) < 4:
        print("Usage: toml-to-bash.py MODE FILE ARG [ARG ...]", file=sys.stderr)
        return 2
    mode, path, *arguments = sys.argv[1:]
    try:
        _run(mode, path, arguments)
    except (OSError, KeyError, TypeError, ValueError) as error:
        location = "/".join(arguments) if arguments else "<missing>"
        print(f"Cannot read TOML value {path}:{location}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
