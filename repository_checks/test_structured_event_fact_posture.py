"""Keep provider event projection explicit, typed, and catalogue-owned."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
import textwrap
import unittest


_CATALOGUE_PATH = Path("magnet_provider/provider_events.py")
_GENERIC_SERIALIZERS = frozenset({"asdict", "astuple", "vars"})


@dataclass(frozen=True, slots=True, kw_only=True)
class _Finding:
    path: Path
    line: int
    reason: str

    def diagnostic(self) -> str:
        return f"{self.path}:{self.line}: {self.reason}"


def _call_name(node: ast.Call) -> str | None:
    function = node.func
    if isinstance(function, ast.Name):
        return function.id
    if isinstance(function, ast.Attribute):
        return function.attr
    return None


def _is_descriptor_selector(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute):
        return True
    return (
        isinstance(node, ast.Call)
        and _call_name(node) == "path"
        and not node.keywords
        and bool(node.args)
        and all(_is_descriptor_selector(argument) for argument in node.args)
    )


def _findings(path: Path, source: str) -> list[_Finding]:
    tree = ast.parse(source, filename=str(path))
    findings: list[_Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in _GENERIC_SERIALIZERS:
                findings.append(
                    _Finding(
                        path=path,
                        line=node.lineno,
                        reason="provider events must not generically serialize objects",
                    )
                )
            if name in {"source", "path"} and path == _CATALOGUE_PATH:
                if node.keywords or not node.args or not all(
                    _is_descriptor_selector(argument) for argument in node.args
                ):
                    findings.append(
                        _Finding(
                            path=path,
                            line=node.lineno,
                            reason=(
                                "event selectors must use actual member descriptors"
                            ),
                        )
                    )
            if name == "_from_facts" and path != _CATALOGUE_PATH:
                findings.append(
                    _Finding(
                        path=path,
                        line=node.lineno,
                        reason="custom event projection belongs in provider_events.py",
                    )
                )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "__dict__"
            and path == _CATALOGUE_PATH
        ):
            findings.append(
                _Finding(
                    path=path,
                    line=node.lineno,
                    reason="provider event projection must not inspect __dict__",
                )
            )
    return sorted(findings, key=lambda finding: (finding.line, finding.reason))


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
    def test_detector_rejects_strings_and_generic_serialization(self) -> None:
        findings = _findings(
            _CATALOGUE_PATH,
            textwrap.dedent(
                """
                class UnsafeEvent(InformationalEvent):
                    input = source("job_ref")

                    @classmethod
                    def observe(cls, value):
                        return cls._from_facts(asdict(value))
                """
            ),
        )
        self.assertEqual(
            {finding.reason for finding in findings},
            {
                "event selectors must use actual member descriptors",
                "provider events must not generically serialize objects",
            },
        )

    def test_detector_accepts_descriptor_paths_and_explicit_facts(self) -> None:
        self.assertEqual(
            _findings(
                _CATALOGUE_PATH,
                textwrap.dedent(
                    """
                    class SafeEvent(InformationalEvent):
                        selection = source(
                            path(SelectedJob.input_facts, InputFacts.job_ref)
                        )

                        @classmethod
                        def observe(cls, value):
                            return cls._from_facts((EventFact("reason", value),))
                    """
                ),
            ),
            [],
        )

    def test_detector_rejects_custom_projection_outside_catalogue(self) -> None:
        findings = _findings(
            Path("magnet_provider/controller.py"),
            "event = AttemptStarted._from_facts(facts)",
        )
        self.assertEqual(
            [finding.reason for finding in findings],
            ["custom event projection belongs in provider_events.py"],
        )

    def test_provider_event_projection_is_structurally_explicit(self) -> None:
        findings = sorted(
            (
                finding
                for display_path, path in _provider_source_paths()
                for finding in _findings(
                    display_path,
                    path.read_text(encoding="utf-8"),
                )
            ),
            key=lambda finding: (finding.path, finding.line, finding.reason),
        )
        if findings:
            self.fail(
                "provider event projection posture violations:\n"
                + "\n".join(finding.diagnostic() for finding in findings)
            )


if __name__ == "__main__":
    unittest.main()
