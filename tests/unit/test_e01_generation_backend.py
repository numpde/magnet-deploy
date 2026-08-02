from __future__ import annotations

import unittest
from types import SimpleNamespace

from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationIndeterminate,
    E01GenerationOutcome,
    require_e01_generation_backend,
)


class _Backend:
    async def ensure_ready(self) -> None:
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
        for port in ("ensure_ready", "generate", "aclose"):
            for defect in ("missing", "noncallable"):
                backend = SimpleNamespace(
                    ensure_ready=lambda: None,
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
                        rf"E01 generation backend {port} must be callable",
                    ):
                        require_e01_generation_backend(backend)

    def test_outcome_vocabulary_is_exact(self) -> None:
        self.assertEqual(
            [(outcome.name, outcome.value) for outcome in E01GenerationOutcome],
            [
                ("SUCCEEDED", "succeeded"),
                ("REQUEST_REJECTED", "request_rejected"),
                ("EXECUTION_FAILED", "execution_failed"),
            ],
        )

    def test_indeterminate_failure_has_one_closed_diagnostic(self) -> None:
        failure = E01GenerationIndeterminate()

        self.assertEqual(
            str(failure),
            "E01 generation has no exact terminal result",
        )
        with self.assertRaises(TypeError):
            E01GenerationIndeterminate("untrusted detail")  # type: ignore[call-arg]


if __name__ == "__main__":
    unittest.main()
