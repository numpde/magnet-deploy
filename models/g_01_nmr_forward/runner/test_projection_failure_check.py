"""Check injected failure ownership synthetically, not release correctness.

A tiny native CPU model supplies inference. Mocked loading and transport expose
the worker's frame count and return status; the opt-in provider recovery proof
separately consumes the actual release and supervisor/container boundaries.
"""

import unittest
from unittest.mock import patch

from magnet.stairway.g_01_nmr_forward.predict import ForwardInference
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_runner_contracts.runner_g_01_nmr_forward import session
from runner import projection_failure_check as check
from runner import serving_worker as worker
from runner.test_serving_worker import _inference, _request


class ProjectionFailureCheckTests(unittest.TestCase):
    def test_original_prediction_then_owned_projection_failure_and_exit_70(self):
        inference = _inference()
        request = _request()
        frames = []

        class Port:
            def sendall(self, frame):
                frames.append(frame)

        original_projection = worker._result_document
        with patch.object(worker, "main", side_effect=lambda: worker.serve(Port(), device="cpu")), \
                patch.object(worker, "_load_inference", return_value=inference) as load, \
                patch.object(worker, "receive_document", return_value=request) as receive, \
                patch.object(ForwardInference, "predict", autospec=True, side_effect=ForwardInference.predict) as predict, \
                self.assertLogs(level="INFO") as logs:
            self.assertEqual(check.main(), 70)
        self.assertIs(worker._result_document, original_projection)
        load.assert_called_once_with(device="cpu")
        predict.assert_called_once()
        self.assertIs(predict.call_args.args[0], inference)
        receive.assert_called_once()
        documents = [parse_canonical_json_bytes(frame[4:]) for frame in frames]
        self.assertEqual(documents[0], {"schema_id": session.READY_SCHEMA_ID})
        self.assertEqual(len(documents), 2)
        self.assertEqual(documents[1]["schema_id"], session.PREDICT_FAILED_SCHEMA_ID)
        self.assertEqual(
            documents[1]["diagnostic"],
            "Cannot return NMR predictions: a predicted value is not a number (NaN) or is infinite.",
        )
        session.validate_predict_response(documents[1], request)
        rendered = repr(documents) + "\n".join(logs.output)
        self.assertIn("event=native_prediction_returned", rendered)
        self.assertIn("phase=projection", rendered)
        self.assertIn("a predicted value is not a number (NaN) or is infinite", "\n".join(logs.output))
        self.assertIn("Synthetic projection failure", rendered)
        self.assertIn("redacted", rendered)
        self.assertNotIn(check.PRIVATE_SENTINEL, rendered)

    def test_non_native_result_does_not_claim_prediction_returned(self):
        with patch.object(check._LOGGER, "info") as event, self.assertRaises(TypeError):
            check._fail_projection(object())
        event.assert_not_called()
