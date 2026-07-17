#!/bin/sh
set -eu

case "${E01_DEVICE:-}" in
    cpu|cuda:0) ;;
    *)
        printf '%s\n' 'E01_DEVICE must be cpu or cuda:0' >&2
        exit 2
        ;;
esac

exec python -P /opt/e01/runner/owner_session_supervisor.py \
    --socket-path /run/magnet/runner.sock \
    "${E01_WORKER_TERMINATE_GRACE_SECONDS:?missing worker terminate grace}" \
    "${E01_WORKER_KILL_WAIT_SECONDS:?missing worker kill wait}" \
    -- \
    python -P /opt/e01/runner/serving_worker.py --device "$E01_DEVICE"
