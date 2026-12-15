#!/bin/sh
set -eu

exec python -P /opt/e01/runner/owner_session_supervisor.py \
    -- \
    python -P -m provider_core.process_worker
