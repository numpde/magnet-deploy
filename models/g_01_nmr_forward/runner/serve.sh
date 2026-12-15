#!/bin/sh
# The SDK owns both the native lifetime and the scientific dispatch protocol.
set -eu

if [ "$#" -ne 0 ]; then
    printf '%s\n' 'Cannot start the SDK G01 worker with legacy private-protocol check arguments.' >&2
    exit 2
fi

exec python -P /opt/g01/runner/owner_session_supervisor.py \
    -- \
    python -P -m provider_core.process_worker
