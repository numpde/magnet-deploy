"""Prove retirement after real inference returns but output projection fails.

Like checkpoint_check.py, this opt-in worker scopes its hook to one process.
Only the projection boundary changes: a copied native result receives a NaN
shift after inference, exercising the worker's authored finite-value rejection.
This does not establish that native inference produced nonfinite output. The
synthetic bearer credential in the cause must never enter failure frames or
participant logs; the surrounding cause remains useful operator evidence.
"""

from dataclasses import replace
import logging
from unittest.mock import patch

from magnet.stairway.g_01_nmr_forward.predict import ForwardResult
from runner import serving_worker as worker


PRIVATE_SENTINEL = "private-g01-projection-fault"
_LOGGER = logging.getLogger("magnet_runner.projection_failure_check")
_ORIGINAL_PROJECTION = worker._result_document


def _fail_projection(result):
    """Inject the fault only after the original predictor returned its result."""

    if type(result) is not ForwardResult:
        raise TypeError("Cannot inject the G01 projection fault: prediction did not return a native ForwardResult.")
    _LOGGER.info("event=native_prediction_returned")
    try:
        return _ORIGINAL_PROJECTION(replace(
            result, h_shifts_ppm=(float("nan"), *result.h_shifts_ppm[1:]),
        ))
    except worker.ServingExecutionError as error:
        raise error from RuntimeError(f"Synthetic projection failure: Bearer {PRIVATE_SENTINEL}")


def main() -> int:
    """Keep production serving unchanged and restore the scoped hook on exit."""

    with patch.object(worker, "_result_document", _fail_projection):
        return worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
