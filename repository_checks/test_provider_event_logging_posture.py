"""Keep event disposition and policy refresh structurally visible.

This check is intentionally structural rather than exhaustive. It catches the
ordinary ways provider code can bypass ``ProviderEventLogging``, load it inline
at emission, or load it more than once in one function. It does not claim to
recognize every object that could eventually write a log record; review still
owns semantic event classification and snapshot placement.

The migration may leave this check red temporarily. Do not weaken the inventory
or add file/function allowlists to make an unfinished migration appear complete.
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
        isinstance(function, ast.Name)
        and function.id in functions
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

    # A local alias remains the same severity authority. Follow only simple name
    # assignments; broader data-flow inference would make this check less
    # predictable without materially improving its review signal.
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
    receiver = function.value
    receiver_name = _dotted_name(receiver)
    return receiver_name in names.policy_classes or receiver_name in {
        "magnet_provider.provider_event_logging.ProviderEventLogging",
        *(f"{module}.ProviderEventLogging" for module in names.policy_modules),
    }


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if not isinstance(node, ast.Attribute):
        return None
    owner = _dotted_name(node.value)
    return None if owner is None else f"{owner}.{node.attr}"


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

    def visit_Call(self, node: ast.Call) -> None:
        if _is_policy_load(node, self._names):
            if self._functions:
                self._loads[self._functions[-1]].append(node)
            else:
                self._module_loads.append(node)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._record_severity(node)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        self._record_severity(node)

    def _record_severity(self, node: ast.expr) -> None:
        method = _selects_severity(node, self._names)
        if method is not None and self._path != _POLICY_PATH:
            self.findings.append(
                _Finding(
                    path=self._path,
                    line=node.lineno,
                    reason=(
                        f"provider code selects {method} logging directly; "
                        "route event disposition through ProviderEventLogging"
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
                    "event policy load must be one named local snapshot within "
                    "the operation",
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
    def test_detector_finds_direct_logging_and_policy_refresh_bypasses(self) -> None:
        findings = _findings(
            Path("example.py"),
            textwrap.dedent(
                """
                import logging as log
                import magnet_provider.provider_event_logging
                import magnet_provider.provider_event_logging as policy_module
                from logging import error as log_error, getLogger as logger
                from magnet_provider.provider_event_logging import ProviderEventLogging as Policy

                local_logger = logger(__name__)
                logger_alias = local_logger
                Policy.load().attempt_started("event")
                policy_module.ProviderEventLogging.load().attempt_started("event")
                magnet_provider.provider_event_logging.ProviderEventLogging.load().attempt_started("event")

                def bad_operation():
                    first = ProviderEventLogging.load()
                    if ready:
                        second = ProviderEventLogging.load()
                    logger_alias.info("event")
                    log.warning("event")
                    log_error("event")

                class ProviderEventLogging:
                    def misleading_exemption(self):
                        local_logger.error("event")

                unrelated.info("protocol method")
                """
            ),
        )

        self.assertEqual(
            [finding.line for finding in findings],
            [10, 11, 12, 15, 17, 18, 19, 20, 24],
        )

    def test_detector_accepts_one_named_operation_snapshot(self) -> None:
        self.assertEqual(
            _findings(
                Path("example.py"),
                textwrap.dedent(
                    """
                    def observe_response():
                        event_logging = ProviderEventLogging.load()
                        event_logging.attempt_started("event")

                    async def observe_each_response(responses):
                        async for response in responses:
                            event_logging = ProviderEventLogging.load()
                            event_logging.response_seen(response)

                    def report_failure():
                        try:
                            run_operation()
                        except OperationFailed:
                            event_logging = ProviderEventLogging.load()
                            event_logging.operation_failed("event")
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
        self.assertEqual(
            _findings(_POLICY_PATH, source),
            [],
        )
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

    def test_provider_sources_have_no_structurally_visible_policy_bypasses(self) -> None:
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
                "provider event logging posture violations:\n"
                + "\n".join(finding.diagnostic() for finding in findings)
            )
