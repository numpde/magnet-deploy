"""Prove retirement after real inference returns but output projection fails.

Like checkpoint_check.py, this opt-in worker scopes its hook to one process.
Only the projection boundary changes; the serving loader, original prediction,
failure frame and exit status remain owned by serving_worker.py. The private
sentinel must never enter published failures or participant logs.
"""

import logging
from unittest.mock import patch

from magnet.stairway.g_01_nmr_forward.predict import ForwardResult
from runner import serving_worker as worker


PRIVATE_SENTINEL = "private-g01-projection-fault"
_LOGGER = logging.getLogger("magnet_runner.projection_failure_check")


def _fail_projection(result):
    """Inject the fault only after the original predictor returned its result."""

    if type(result) is not ForwardResult:
        raise TypeError("Cannot inject the G01 projection fault: prediction did not return a native ForwardResult.")
    _LOGGER.info("event=native_prediction_returned")
    raise RuntimeError(PRIVATE_SENTINEL)


def main() -> int:
    """Keep production serving unchanged and restore the scoped hook on exit."""

    with patch.object(worker, "_result_document", _fail_projection):
        return worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
