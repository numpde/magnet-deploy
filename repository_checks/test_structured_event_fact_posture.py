"""Reject repeated field labels in structured provider event text."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
import re
import textwrap
import unittest


_FIELD_NAME = r"[a-z][a-z0-9_]*"
_INTERPOLATED_FIELD = re.compile(rf"(?P<name>{_FIELD_NAME})=$")
_LITERAL_FIELD = re.compile(
    rf"(?:^|[ ;])(?P<name>{_FIELD_NAME})="
    r"(?P<value>[a-zA-Z0-9][a-zA-Z0-9_.:-]*)"
    r"(?=$|[ ;])"
)
_PERCENT_FIELD = re.compile(
    rf"(?:^|[ ;])(?P<name>{_FIELD_NAME})="
    r"(?P<placeholder>%[-+0 #]*\d*(?:\.\d+)?[diouxXeEfFgGcrsa])"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Finding:
    path: Path
    line: int
    field: str
    shape: str

    def diagnostic(self) -> str:
        return (
            f"{self.path}:{self.line}: structured event field {self.field!r} "
            f"repeats its label in {self.shape}; render the owning expression "
            "with debug f-string syntax"
        )


def _is_debug_expression(
    source: str,
    formatted: ast.FormattedValue,
) -> bool:
    """Recognize ``{expression=}`` without relying on version-specific AST spans."""

    value = formatted.value
    if value.lineno != value.end_lineno or formatted.conversion != ord("r"):
        return False
    line = source.splitlines()[value.lineno - 1].encode("utf-8")
    return (
        line[value.col_offset - 1 : value.col_offset] == b"{"
        and line[value.end_col_offset : value.end_col_offset + 1] == b"="
    )


def _interpolation_findings(
    path: Path,
    source: str,
    joined: ast.JoinedStr,
) -> list[_Finding]:
    findings: list[_Finding] = []
    for literal, formatted in zip(joined.values, joined.values[1:], strict=False):
        if not (
            isinstance(literal, ast.Constant)
            and isinstance(literal.value, str)
            and isinstance(formatted, ast.FormattedValue)
        ):
            continue
        match = _INTERPOLATED_FIELD.search(literal.value)
        if match is None:
            continue
        field = match.group("name")
        if _is_debug_expression(source, formatted):
            continue
        expression = ast.unparse(formatted.value)
        shape = (
            "same-name interpolation"
            if expression == field
            else f"interpolation of {expression!r}"
        )
        findings.append(
            _Finding(
                path=path,
                line=formatted.lineno,
                field=field,
                shape=shape,
            )
        )
    return findings


def _constant_findings(path: Path, literal: ast.Constant) -> list[_Finding]:
    if not isinstance(literal.value, str):
        return []
    findings = [
        _Finding(
            path=path,
            line=literal.lineno + literal.value[: match.start()].count("\n"),
            field=match.group("name"),
            shape=f"literal assignment to {match.group('value')!r}",
        )
        for match in _LITERAL_FIELD.finditer(literal.value)
    ]
    findings.extend(
        _Finding(
            path=path,
            line=literal.lineno + literal.value[: match.start()].count("\n"),
            field=match.group("name"),
            shape=f"percent placeholder {match.group('placeholder')!r}",
        )
        for match in _PERCENT_FIELD.finditer(literal.value)
    )
    return findings


def _findings(path: Path, source: str) -> list[_Finding]:
    tree = ast.parse(source, filename=str(path))
    findings: list[_Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            findings.extend(_interpolation_findings(path, source, node))
        elif isinstance(node, ast.Constant):
            findings.extend(_constant_findings(path, node))
    return sorted(
        findings,
        key=lambda finding: (finding.line, finding.field, finding.shape),
    )


def _package_source_paths(
    package: str,
    *,
    display_root: Path,
) -> tuple[tuple[Path, Path], ...]:
    spec = find_spec(package)
    if spec is None or spec.submodule_search_locations is None:
        raise AssertionError(f"installed provider package is unavailable: {package}")
    roots = tuple(Path(location) for location in spec.submodule_search_locations)
    if len(roots) != 1:
        raise AssertionError(
            f"provider package must have one source root: {package}; roots={roots!r}"
        )
    root = roots[0]
    return tuple(
        (display_root / path.relative_to(root), path)
        for path in sorted(root.rglob("*.py"))
    )


def _provider_source_paths() -> tuple[tuple[Path, Path], ...]:
    return (
        *_package_source_paths(
            "magnet_provider",
            display_root=Path("magnet_provider"),
        ),
        *_package_source_paths(
            "magnet_provider_bindings.e_01_jvae_nmrexp",
            display_root=Path(
                "models/e_01_jvae_nmrexp/provider/"
                "magnet_provider_bindings/e_01_jvae_nmrexp"
            ),
        ),
    )


class StructuredEventFactPostureTests(unittest.TestCase):
    def test_detector_flags_same_name_interpolation(self) -> None:
        findings = _findings(
            Path("example.py"),
            'message = f"configuration_id={configuration_id} "',
        )

        self.assertEqual(
            [(1, "configuration_id", "same-name interpolation")],
            [(finding.line, finding.field, finding.shape) for finding in findings],
        )

    def test_detector_flags_differently_named_interpolation(self) -> None:
        findings = _findings(
            Path("example.py"),
            'message = f"reason={error.stage!r}"',
        )

        self.assertEqual(
            [(1, "reason", "interpolation of 'error.stage'")],
            [(finding.line, finding.field, finding.shape) for finding in findings],
        )

    def test_detector_flags_literal_assignment(self) -> None:
        findings = _findings(
            Path("example.py"),
            'message = "interpreter_event=endpoint_failed; ready=true"',
        )

        self.assertEqual(
            [
                (1, "interpreter_event", "literal assignment to 'endpoint_failed'"),
                (1, "ready", "literal assignment to 'true'"),
            ],
            [(finding.line, finding.field, finding.shape) for finding in findings],
        )

    def test_detector_flags_percent_placeholder(self) -> None:
        findings = _findings(
            Path("example.py"),
            'message = "provider_attempt_key=%s; retry_count=%d"',
        )

        self.assertEqual(
            [
                (1, "provider_attempt_key", "percent placeholder '%s'"),
                (1, "retry_count", "percent placeholder '%d'"),
            ],
            [(finding.line, finding.field, finding.shape) for finding in findings],
        )

    def test_detector_accepts_debug_f_string_fields(self) -> None:
        source = textwrap.dedent(
            """
            message = (
                f"{interpreter_event=}; "
                f"{configuration_id=}; "
            )
            """
        )

        self.assertEqual([], _findings(Path("example.py"), source))

    def test_detector_accepts_debug_attribute_expressions(self) -> None:
        self.assertEqual(
            [],
            _findings(Path("example.py"), 'note = "µ"; message = f"{error.stage=}"'),
        )

    def test_provider_events_do_not_repeat_structured_field_labels(self) -> None:
        findings = sorted(
            [
                finding
                for display_path, path in _provider_source_paths()
                for finding in _findings(
                    display_path,
                    path.read_text(encoding="utf-8"),
                )
            ],
            key=lambda finding: (finding.path, finding.line, finding.field),
        )
        if findings:
            self.fail(
                "structured provider event fields with repeated labels:\n"
                + "\n".join(finding.diagnostic() for finding in findings)
            )
