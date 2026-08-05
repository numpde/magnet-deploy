from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider

PROVIDER = Path(magnet_provider.__file__).resolve().parent


class ProviderPacingPostureTests(unittest.TestCase):
    def test_pacing_symbols_have_one_declaration_owner(self) -> None:
        tree = ast.parse((PROVIDER / "provider_pacing.py").read_text())
        declarations = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        declarations.update(
            node.target.id
            for node in ast.walk(tree)
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
        )
        self.assertEqual(
            declarations & {
                "ProviderPace",
                "require_provider_pace",
                "call_provider_pace",
                "paced_wait",
            },
            {
                "ProviderPace",
                "require_provider_pace",
                "call_provider_pace",
                "paced_wait",
            },
        )
        for path in (
            "provider_supervision.py",
            "provider_process.py",
            "analysis_lane_service.py",
        ):
            removed_alias = "AnalysisLane" + "Pace"
            self.assertNotIn(removed_alias, (PROVIDER / path).read_text())
        supervision = ast.parse((PROVIDER / "provider_supervision.py").read_text())
        declared = {
            node.name
            for node in ast.walk(supervision)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        self.assertNotIn("ProviderPace", declared)
        self.assertNotIn("paced_wait", declared)

    def test_adapters_only_call_the_shared_invocation_boundary(self) -> None:
        for name in (
            "provider_supervision.py",
            "provider_process.py",
            "analysis_lane_service.py",
        ):
            tree = ast.parse((PROVIDER / name).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotEqual(node.func.id, "pace", f"direct pace call in {name}")

    def test_only_process_root_selects_concrete_wait(self) -> None:
        process = (PROVIDER / "provider_process.py").read_text()
        self.assertIn("pace=paced_wait", process)
        for name in ("provider_supervision.py", "analysis_lane_service.py"):
            self.assertNotIn("paced_wait", (PROVIDER / name).read_text())

    def test_no_pacing_object_registry_timer_or_dispatch_surface(self) -> None:
        for name in (
            "provider_pacing.py",
            "provider_supervision.py",
            "provider_process.py",
            "analysis_lane_service.py",
        ):
            source = (PROVIDER / name).read_text()
            self.assertNotRegex(source, r"Pacing(?:Object|Registry|Timer|Service)|dynamic_dispatch")
