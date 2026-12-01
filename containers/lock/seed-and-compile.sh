#!/bin/sh
set -eu

# Keep version preferences while resolving artifact hashes for this target.
sed '/^[[:space:]]*--hash=sha256:/d; s/[[:space:]]*\\$//' \
    /seed/requirements.lock > /out/requirements.lock
exec uv "$@"
