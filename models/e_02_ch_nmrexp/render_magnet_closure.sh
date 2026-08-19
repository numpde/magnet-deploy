#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=b031705935788a1de56447b2b635a8a84f1dd961
export MAGNET_CLOSURE_EXPECTED_SHA256=88b32976d06f6780a16e9f8463cc8f3c079b6af779be461ef63a7b1bd6a1d0cb
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=86acaa9cb1f9de3d277972b01d593b193712cb0a776f506c08fb2409f1fae448
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
