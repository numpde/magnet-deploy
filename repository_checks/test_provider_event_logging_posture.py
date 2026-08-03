"""Keep provider event schema, projection, and disposition centralized.

The catalogue owns concrete event declarations and safe projection. Producers
may load one named policy snapshot per operation and may invoke only ``emit`` on
that snapshot. The policy module alone may select a logging severity.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import tempfile
import textwrap
import unittest


_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_POLICY_PATH = Path("magnet_provider/provider_event_logging.py")
_CATALOGUE_PATH = Path("magnet_provider/provider_events.py")
_EVENT_BASE_NAMES = frozenset(
    {
        "ProviderEvent",
        "DebugEvent",
        "InformationalEvent",
        "WarningEvent",
        "ErrorEvent",
    }
)
_SEVERITY_METHODS = frozenset(
    {
        "critical",
        "debug",
        "error",
        "exception",
        "fatal",
        "info",
        "log",
        "warn",
        "warning",
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class _Finding:
    path: Path
    line: int
    reason: str

    def diagnostic(self) -> str:
        return f"{self.path}:{self.line}: {self.reason}"


@dataclass(frozen=True, slots=True)
class _LoggingNames:
    modules: frozenset[str]
    get_logger_functions: frozenset[str]
    severity_functions: frozenset[str]
    loggers: frozenset[str]
    policy_classes: frozenset[str]
    policy_modules: frozenset[str]


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if not isinstance(node, ast.Attribute):
        return None
    owner = _dotted_name(node.value)
    return None if owner is None else f"{owner}.{node.attr}"


def _imported_names(
    tree: ast.Module,
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    modules: set[str] = set()
    get_logger_functions: set[str] = set()
    severity_functions: set[str] = set()
    policy_classes = {"ProviderEventLogging"}
    policy_modules: set[str] = set()
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            for imported in statement.names:
                if imported.name == "logging":
                    modules.add(imported.asname or "logging")
                elif (
                    imported.name == "magnet_provider.provider_event_logging"
                    and imported.asname is not None
                ):
                    policy_modules.add(imported.asname)
        elif isinstance(statement, ast.ImportFrom) and statement.module == "logging":
            for imported in statement.names:
                local_name = imported.asname or imported.name
                if imported.name == "getLogger":
                    get_logger_functions.add(local_name)
                elif imported.name in _SEVERITY_METHODS:
                    severity_functions.add(local_name)
        elif (
            isinstance(statement, ast.ImportFrom)
            and statement.module == "magnet_provider.provider_event_logging"
        ):
            for imported in statement.names:
                if imported.name == "ProviderEventLogging":
                    policy_classes.add(imported.asname or imported.name)
    return (
        modules,
        get_logger_functions,
        severity_functions,
        policy_classes,
        policy_modules,
    )


def _is_get_logger(
    expression: ast.expr,
    *,
    modules: set[str],
    functions: set[str],
) -> bool:
    if not isinstance(expression, ast.Call):
        return False
    function = expression.func
    return (
        isinstance(function, ast.Name) and function.id in functions
    ) or (
        isinstance(function, ast.Attribute)
        and function.attr == "getLogger"
        and isinstance(function.value, ast.Name)
        and function.value.id in modules
    )


def _logging_names(tree: ast.Module) -> _LoggingNames:
    (
        modules,
        get_logger_functions,
        severity_functions,
        policy_classes,
        policy_modules,
    ) = _imported_names(tree)
    loggers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_get_logger(
            node.value,
            modules=modules,
            functions=get_logger_functions,
        ):
            loggers.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
            and _is_get_logger(
                node.value,
                modules=modules,
                functions=get_logger_functions,
            )
        ):
            loggers.add(node.target.id)

    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            if not isinstance(value, ast.Name) or value.id not in loggers:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in loggers:
                    loggers.add(target.id)
                    changed = True
    return _LoggingNames(
        modules=frozenset(modules),
        get_logger_functions=frozenset(get_logger_functions),
        severity_functions=frozenset(severity_functions),
        loggers=frozenset(loggers),
        policy_classes=frozenset(policy_classes),
        policy_modules=frozenset(policy_modules),
    )


def _selects_severity(node: ast.expr, names: _LoggingNames) -> str | None:
    if isinstance(node, ast.Name) and node.id in names.severity_functions:
        return node.id
    if not isinstance(node, ast.Attribute) or node.attr not in _SEVERITY_METHODS:
        return None
    owner = node.value
    if isinstance(owner, ast.Name) and owner.id in {*names.modules, *names.loggers}:
        return node.attr
    if _is_get_logger(
        owner,
        modules=set(names.modules),
        functions=set(names.get_logger_functions),
    ):
        return node.attr
    return None


def _is_policy_load(node: ast.Call, names: _LoggingNames) -> bool:
    function = node.func
    if not isinstance(function, ast.Attribute) or function.attr != "load":
        return False
    receiver_name = _dotted_name(function.value)
    return receiver_name in names.policy_classes or receiver_name in {
        "magnet_provider.provider_event_logging.ProviderEventLogging",
        *(f"{module}.ProviderEventLogging" for module in names.policy_modules),
    }


def _is_policy_receiver(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and (
        node.id == "event_logging" or node.id.endswith("_event_logging")
    )


class _PostureCollector(ast.NodeVisitor):
    def __init__(
        self,
        path: Path,
        names: _LoggingNames,
        parents: dict[ast.AST, ast.AST],
    ) -> None:
        self._path = path
        self._names = names
        self._parents = parents
        self._functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        self._loads: dict[ast.FunctionDef | ast.AsyncFunctionDef, list[ast.Call]] = {}
        self._module_loads: list[ast.Call] = []
        self.findings: list[_Finding] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._functions.append(node)
        self._loads.setdefault(node, [])
        self.generic_visit(node)
        self._functions.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if self._path != _CATALOGUE_PATH and any(
            (_dotted_name(base) or "").rsplit(".", 1)[-1] in _EVENT_BASE_NAMES
            for base in node.bases
        ):
            self.findings.append(
                _Finding(
                    path=self._path,
                    line=node.lineno,
                    reason="concrete provider events belong in provider_events.py",
                )
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_policy_load(node, self._names):
            if self._functions:
                self._loads[self._functions[-1]].append(node)
            else:
                self._module_loads.append(node)
        if isinstance(node.func, ast.Attribute) and _is_policy_receiver(
            node.func.value
        ):
            if node.func.attr != "emit":
                self.findings.append(
                    _Finding(
                        path=self._path,
                        line=node.lineno,
                        reason=(
                            "provider event policy exposes only emit to producers"
                        ),
                    )
                )
            elif len(node.args) != 1 or node.keywords:
                self.findings.append(
                    _Finding(
                        path=self._path,
                        line=node.lineno,
                        reason="event emission requires one positional event",
                    )
                )
            elif isinstance(
                node.args[0],
                (ast.Constant, ast.JoinedStr, ast.Dict, ast.List, ast.Set),
            ):
                self.findings.append(
                    _Finding(
                        path=self._path,
                        line=node.lineno,
                        reason="event emission requires a typed event object",
                    )
                )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        method = _selects_severity(node, self._names)
        if method is not None and self._path != _POLICY_PATH:
            self.findings.append(
                _Finding(
                    path=self._path,
                    line=node.lineno,
                    reason=(
                        f"provider code selects {method} logging directly; "
                        "route disposition through ProviderEventLogging"
                    ),
                )
            )
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        method = _selects_severity(node, self._names)
        if method is not None and self._path != _POLICY_PATH:
            self.findings.append(
                _Finding(
                    path=self._path,
                    line=node.lineno,
                    reason=(
                        f"provider code selects {method} logging directly; "
                        "route disposition through ProviderEventLogging"
                    ),
                )
            )

    def finish(self) -> None:
        for node in self._module_loads:
            self._record_bad_load(node, "policy snapshot is not local to a function")
        for function, loads in self._loads.items():
            if len(loads) > 1:
                for node in loads:
                    self._record_bad_load(
                        node,
                        f"{function.name} loads event policy more than once",
                    )
                continue
            if loads and not self._is_named_local_assignment(loads[0]):
                self._record_bad_load(
                    loads[0],
                    "event policy load must be one named local snapshot",
                )

    def _is_named_local_assignment(self, load: ast.Call) -> bool:
        assignment = self._parents.get(load)
        return (
            isinstance(assignment, ast.Assign)
            and assignment.value is load
            and len(assignment.targets) == 1
            and isinstance(assignment.targets[0], ast.Name)
        ) or (
            isinstance(assignment, ast.AnnAssign)
            and assignment.value is load
            and isinstance(assignment.target, ast.Name)
        )

    def _record_bad_load(self, node: ast.Call, reason: str) -> None:
        self.findings.append(
            _Finding(path=self._path, line=node.lineno, reason=reason)
        )


def _findings(path: Path, source: str) -> list[_Finding]:
    tree = ast.parse(source, filename=str(path))
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    collector = _PostureCollector(path, _logging_names(tree), parents)
    collector.visit(tree)
    collector.finish()
    return sorted(collector.findings, key=lambda finding: finding.line)


def _provider_source_paths(repository_root: Path = _REPOSITORY_ROOT) -> tuple[Path, ...]:
    paths = set((repository_root / "magnet_provider").rglob("*.py"))
    for source_root in ("models", "products"):
        paths.update(
            path
            for provider_root in (repository_root / source_root).glob("*/provider")
            for path in provider_root.rglob("*.py")
        )
    return tuple(sorted(paths))


class ProviderEventLoggingPostureTests(unittest.TestCase):
    def test_detector_rejects_bypasses_and_scattered_events(self) -> None:
        findings = _findings(
            Path("example.py"),
            textwrap.dedent(
                """
                import logging
                from magnet_provider.provider_events import InformationalEvent

                class ScatteredEvent(InformationalEvent):
                    pass

                def bad_operation():
                    event_logging = ProviderEventLogging.load()
                    event_logging.attempt_started("text")
                    event_logging.emit("text")
                    logging.warning("text")
                """
            ),
        )
        self.assertEqual(
            {finding.reason for finding in findings},
            {
                "concrete provider events belong in provider_events.py",
                "provider event policy exposes only emit to producers",
                "event emission requires a typed event object",
                (
                    "provider code selects warning logging directly; "
                    "route disposition through ProviderEventLogging"
                ),
            },
        )

    def test_detector_accepts_one_named_snapshot_and_typed_emission(self) -> None:
        self.assertEqual(
            _findings(
                Path("example.py"),
                textwrap.dedent(
                    """
                    def observe_response(response):
                        event_logging = ProviderEventLogging.load()
                        event_logging.emit(ResponseObserved(response))

                    def report_failure(event_logging, error):
                        event_logging.emit(ProcessFailed.observe(error))
                    """
                ),
            ),
            [],
        )

    def test_only_the_policy_file_may_select_logging_severity(self) -> None:
        source = textwrap.dedent(
            """
            import logging
            _LOGGER = logging.getLogger(__name__)
            _LOGGER.info("event")
            """
        )
        self.assertEqual(_findings(_POLICY_PATH, source), [])
        self.assertEqual(len(_findings(Path("other.py"), source)), 1)

    def test_source_inventory_covers_provider_code_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            included = (
                root / "magnet_provider/core.py",
                root / "models/one/provider/binding.py",
                root / "products/default/provider/product.py",
            )
            excluded = (
                root / "models/one/runner/main.py",
                root / "repository_checks/check.py",
            )
            for path in (*included, *excluded):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertEqual(set(_provider_source_paths(root)), set(included))

    def test_provider_sources_follow_central_event_posture(self) -> None:
        findings = sorted(
            (
                finding
                for path in _provider_source_paths()
                for finding in _findings(
                    path.relative_to(_REPOSITORY_ROOT),
                    path.read_text(encoding="utf-8"),
                )
            ),
            key=lambda finding: (finding.path, finding.line),
        )
        if findings:
            self.fail(
                "provider event posture violations:\n"
                + "\n".join(finding.diagnostic() for finding in findings)
            )
