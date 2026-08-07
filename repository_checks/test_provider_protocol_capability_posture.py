"""Prove each campaign consumes only its owned Server A capability port."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


ROOT = Path(magnet_provider.__file__).resolve().parent
NARROW = {
    "ProviderJobInputClient": ("read_job_input",),
    "ProviderAttemptStartClient": ("start_attempt",),
    "ProviderAttemptReadClient": ("read_execution_attempt",),
    "ProviderAttemptProgressClient": ("report_attempt_progress",),
    "ProviderTerminalMutationClient": ("complete_attempt", "fail_attempt"),
}


class ProviderProtocolCapabilityPostureTests(unittest.TestCase):
    def test_narrow_protocols_and_complete_composition(self) -> None:
        tree = _parse(ROOT / "provider_protocol.py")
        classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
        for name, methods in NARROW.items():
            with self.subTest(name=name):
                declared = {
                    node.name
                    for node in classes[name].body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                }
                self.assertEqual(declared, set(methods))
        complete = classes["ProviderProtocolClient"]
        self.assertFalse(
            any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                for node in complete.body
            )
        )

    def test_campaign_modules_use_only_narrow_ports(self) -> None:
        execution = (ROOT / "analysis_execution.py").read_text(encoding="utf-8")
        observation = (ROOT / "attempt_observation.py").read_text(encoding="utf-8")
        delivery = (ROOT / "terminal_delivery.py").read_text(encoding="utf-8")
        self.assertNotIn("ProviderProtocolClient", execution)
        self.assertNotIn("require_provider_protocol_client", execution)
        self.assertNotIn("ProviderProtocolClient", observation)
        self.assertNotIn("require_provider_protocol_client", observation)
        self.assertNotIn("ProviderProtocolClient", delivery)
        self.assertNotIn("require_provider_protocol_client", delivery)
        for source, forbidden in (
            (
                execution,
                (
                    "read_job_input",
                    "start_attempt",
                    "read_execution_attempt",
                    "complete_attempt",
                    "fail_attempt",
                ),
            ),
            (
                observation,
                (
                    "read_job_input",
                    "start_attempt",
                    "report_attempt_progress",
                    "complete_attempt",
                    "fail_attempt",
                ),
            ),
            (
                delivery,
                ("read_job_input", "start_attempt", "report_attempt_progress"),
            ),
        ):
            for operation in forbidden:
                self.assertNotIn(operation, source)

    def test_delivery_requires_only_terminal_mutation_capability(self) -> None:
        source = (ROOT / "terminal_delivery.py").read_text(encoding="utf-8")
        self.assertIn("ProviderTerminalMutationClient", source)
        self.assertNotIn("ProviderAttemptReadClient", source)
        self.assertIn("require_provider_terminal_mutation_client", source)
        self.assertNotIn("require_provider_attempt_read_client", source)
        self.assertNotIn("read_execution_attempt", source)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
