"""Keep fatal provider classifications bounded and their operator context clear."""

import unittest

from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import FatalRun
from magnet_provider.run_outcome import FatalRunError


class FatalRunErrorTests(unittest.TestCase):
    def test_reason_remains_the_machine_classification_with_provider_context(self):
        error = FatalRunError("provider_start_failed")
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(error.reason, "provider_start_failed")
        self.assertIn("provider", str(error).lower())
        self.assertIn(error.reason, str(error))
        self.assertFalse(hasattr(error, "evidence"))

    def test_invalid_reasons_are_rejected_without_rendering_private_objects(self):
        class PrivateReason:
            def __repr__(self):
                raise AssertionError("A private reason must not be rendered")

        for reason in ("", "Invalid reason", "x" * 161, "bad\nreason", PrivateReason()):
            with self.subTest(reason_type=type(reason).__name__), self.assertRaises(ValueError) as caught:
                FatalRunError(reason)
            self.assertIn("reason", str(caught.exception))
            self.assertIn("160", str(caught.exception))
        self.assertEqual(FatalRunError("x" * 160).reason, "x" * 160)

    def test_actual_operator_event_carries_the_same_bounded_reason(self):
        error = FatalRunError("provider_start_failed")
        with self.assertLogs("magnet_provider.provider_event_logging", level="INFO") as captured:
            ProviderEventLogging.load().emit(FatalRun(implementation_ref="e01", error_reason=error.reason))
        self.assertIn(error.reason, " ".join(captured.output))
        self.assertIn("implementation_ref='e01'", " ".join(captured.output))
