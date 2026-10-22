from __future__ import annotations

import unittest
from types import SimpleNamespace

from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationRejected,
    E01GenerationUnavailable,
    require_e01_generation_backend,
)


class _Backend:
    async def ensure_ready(self) -> None:
        pass

    async def validate_model_input(self, **_arguments: object) -> None:
        pass

    async def generate(self, **_arguments: object) -> object:
        raise AssertionError("generation was not expected")

    async def aclose(self) -> None:
        pass


class E01GenerationBackendTests(unittest.TestCase):
    def test_validator_returns_the_exact_backend(self) -> None:
        backend = _Backend()

        self.assertIs(require_e01_generation_backend(backend), backend)

    def test_validator_rejects_each_missing_or_noncallable_port(self) -> None:
        for port in ("ensure_ready", "validate_model_input", "generate", "aclose"):
            for defect in ("missing", "noncallable"):
                backend = SimpleNamespace(
                    ensure_ready=lambda: None,
                    validate_model_input=lambda: None,
                    generate=lambda: None,
                    aclose=lambda: None,
                )
                if defect == "missing":
                    delattr(backend, port)
                else:
                    setattr(backend, port, None)
                with self.subTest(port=port, defect=defect):
                    with self.assertRaisesRegex(
                        TypeError,
                        rf"generation backend {port} must be callable",
                    ):
                        require_e01_generation_backend(backend)

    def test_failure_vocabulary_retains_exact_diagnostics(self) -> None:
        diagnostic = "runner supplied exact evidence"
        rejected = E01GenerationRejected(diagnostic)
        failed = E01GenerationFailed(diagnostic)

        self.assertEqual(rejected.diagnostic, diagnostic)
        self.assertEqual(failed.diagnostic, diagnostic)
        self.assertNotEqual(rejected, failed)

    def test_backend_exceptions_have_closed_diagnostics(self) -> None:
        for exception_type, diagnostic in (
            (
                E01GenerationUnavailable,
                "generation backend is unavailable",
            ),
            (
                E01GenerationIndeterminate,
                "generation has no exact terminal result",
            ),
        ):
            with self.subTest(exception_type=exception_type):
                self.assertEqual(str(exception_type()), diagnostic)
                with self.assertRaises(TypeError):
                    exception_type("untrusted detail")  # type: ignore[call-arg]


if __name__ == "__main__":
    unittest.main()
