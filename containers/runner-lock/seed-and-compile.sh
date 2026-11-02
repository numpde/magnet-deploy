#!/bin/sh
set -eu

# A migration candidate constrains selected dependencies to current versions.
if [ "${RUNNER_LOCK_FORMAT:-requirements}" = pylock ]; then
    exec uv pip compile "$@" --constraint /seed/requirements.lock --output-file /out/pylock.toml
fi

# uv treats an existing output as version preferences, not hard constraints.
cp /seed/requirements.lock /out/requirements.lock
exec uv pip compile "$@" --output-file /out/requirements.lock
