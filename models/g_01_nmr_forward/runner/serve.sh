#!/bin/sh
# Retain E02's supervisor-owned lifetime and explicit device selection for G01.
set -eu

case "$#:$*" in
    0:) worker=/opt/g01/runner/serving_worker.py ;;
    1:--checkpoint-check) worker=/opt/g01/runner/checkpoint_check.py ;;
    1:--projection-failure-check) worker=/opt/g01/runner/projection_failure_check.py ;;
    *)
        printf '%s\n' 'Cannot start G01 runner: use no arguments for serving, --checkpoint-check for fidelity, or --projection-failure-check for the opt-in recovery proof.' >&2
        exit 2
        ;;
esac

case "${G01_DEVICE:-}" in
    cpu|cuda:0) ;;
    *)
        printf '%s\n' 'Cannot start G01 runner: G01_DEVICE must be cpu or cuda:0.' >&2
        exit 2
        ;;
esac

exec python -P /opt/g01/runner/owner_session_supervisor.py \
    "${G01_WORKER_TERMINATE_GRACE_SECONDS:?Cannot start G01 runner: G01_WORKER_TERMINATE_GRACE_SECONDS is required.}" \
    "${G01_WORKER_KILL_WAIT_SECONDS:?Cannot start G01 runner: G01_WORKER_KILL_WAIT_SECONDS is required.}" \
    -- \
    python -P "$worker" --device "$G01_DEVICE"
