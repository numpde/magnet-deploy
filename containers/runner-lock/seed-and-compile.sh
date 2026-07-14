#!/bin/sh
set -eu

# uv treats an existing output as version preferences, not hard constraints:
# direct intent changes can supersede old pins while unrelated pins stay stable.
cp /seed/requirements.lock /out/requirements.lock
exec uv pip compile "$@"
