#!/bin/sh
set -eu

case "${E02_DEVICE:-}" in
    cpu|cuda:0) ;;
    *)
        printf '%s\n' 'E02_DEVICE must be cpu or cuda:0' >&2
        exit 2
        ;;
esac

exec python -P /opt/e02/runner/owner_session_supervisor.py \
    "${E02_WORKER_TERMINATE_GRACE_SECONDS:?missing worker terminate grace}" \
    "${E02_WORKER_KILL_WAIT_SECONDS:?missing worker kill wait}" \
    -- \
    python -P /opt/e02/runner/serving_worker.py --device "$E02_DEVICE"
