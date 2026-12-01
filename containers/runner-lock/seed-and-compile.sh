#!/bin/sh
set -eu

# A migration candidate constrains selected dependencies to current versions.
if [ "${RUNNER_LOCK_FORMAT:-requirements}" = pylock ]; then
    exec uv pip compile "$@" --constraint /seed/requirements.lock --output-file /out/pylock.toml
fi

# Retain version preferences, not hashes from another Python/platform target.
# uv can otherwise reuse an old wheel hash without resolving its new ABI.
sed '/^[[:space:]]*--hash=sha256:/d; s/[[:space:]]*\\$//' \
    /seed/requirements.lock > /out/requirements.lock
exec uv pip compile "$@" --output-file /out/requirements.lock
