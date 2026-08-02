"""Prove the embedded fixture's resource-free one-shot runtime owner."""

import unittest

from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
)
from magnet_provider_bindings.embedded_fixture.processor import (
    EmbeddedFixtureProcessor,
)
from magnet_provider_bindings.embedded_fixture.runtime_owner import (
    EmbeddedFixtureRuntime,
)


class EmbeddedFixtureRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_owner_is_immediately_closable_and_runnerless(self) -> None:
        runtime = EmbeddedFixtureRuntime()

        self.assertFalse(hasattr(runtime, "processor"))
        await runtime.interrupt()
        await runtime.aclose()

        with self.assertRaisesRegex(RuntimeError, "cannot activate again"):
            runtime.activate(EmbeddedFixtureBindingConfig("result"))

    async def test_activation_returns_one_processor_and_is_one_shot(self) -> None:
        runtime = EmbeddedFixtureRuntime()
        processor = runtime.activate(EmbeddedFixtureBindingConfig("result"))

        self.assertIs(type(processor), EmbeddedFixtureProcessor)
        with self.assertRaisesRegex(RuntimeError, "cannot activate again"):
            runtime.activate(EmbeddedFixtureBindingConfig("second"))
        await runtime.aclose()


if __name__ == "__main__":
    unittest.main()
