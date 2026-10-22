#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=bde0e5a0f864a10808e12cca5f40e3e19cf1658d
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=4fbcc7c49299285fe256614964ccfb47d5eee7ebd8c39e26b1b01bdfdb1fe228
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=7dbbb805a46f1d711c7c60e224b28f61b4865f24675f1ebf1ecf56792f453e57
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
