from __future__ import annotations

import unittest
from unittest.mock import Mock

from magnet_provider.analysis_runtime import (
    PreparedRuntimeActivation,
    require_analysis_runtime_owner,
)


class _Owner:
    async def interrupt(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


class AnalysisRuntimeOwnerTests(unittest.TestCase):
    def test_validator_returns_the_exact_owner(self) -> None:
        owner = _Owner()

        self.assertIs(require_analysis_runtime_owner(owner), owner)

    def test_validator_requires_callable_cleanup_ports(self) -> None:
        for port in ("interrupt", "aclose"):
            for value in (None, object()):
                with self.subTest(port=port, value=value), self.assertRaisesRegex(
                    TypeError, f"runtime.{port}"
                ):
                    owner = _Owner()
                    setattr(owner, port, value)
                    require_analysis_runtime_owner(owner)


class PreparedRuntimeActivationTests(unittest.TestCase):
    def test_plan_construction_invokes_neither_phase(self) -> None:
        construct = Mock()
        activate = Mock()

        prepared = PreparedRuntimeActivation(
            construct_owner=construct,
            activate_owner=activate,
        )

        self.assertIs(prepared.construct_owner, construct)
        self.assertIs(prepared.activate_owner, activate)
        construct.assert_not_called()
        activate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
