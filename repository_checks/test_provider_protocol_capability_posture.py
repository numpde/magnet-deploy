"""Keep effect campaigns coupled only to the Server A capability they use."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_CAMPAIGN_CAPABILITIES = {
    ("analysis_execution.py", "execute_analysis_until_available"):
        "ProviderAttemptProgressClient",
    ("attempt_observation.py", "begin_attempt_observation"):
        "ProviderAttemptReadClient",
    ("terminal_delivery.py", "deliver_terminal_command"):
        "TerminalDeliveryProviderClient",
}


class ProviderProtocolCapabilityPostureTests(unittest.TestCase):
    def test_campaign_provider_clients_use_their_narrow_capabilities(self) -> None:
        for (module_name, function_name), capability in (
            _CAMPAIGN_CAPABILITIES.items()
        ):
            with self.subTest(module=module_name, function=function_name):
                tree = ast.parse(
                    (_PROVIDER_ROOT / module_name).read_text(encoding="utf-8"),
                    filename=module_name,
                )
                function = next(
                    node
                    for node in tree.body
                    if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == function_name
                )
                provider_client = next(
                    argument
                    for argument in (
                        *function.args.posonlyargs,
                        *function.args.args,
                        *function.args.kwonlyargs,
                    )
                    if argument.arg == "provider_client"
                )
                self.assertEqual(
                    _annotation_name(provider_client.annotation),
                    capability,
                )


def _annotation_name(annotation: ast.expr | None) -> str | None:
    if isinstance(annotation, ast.Name):
        return annotation.id
    if isinstance(annotation, ast.Attribute):
        return annotation.attr
    return None


if __name__ == "__main__":
    unittest.main()
