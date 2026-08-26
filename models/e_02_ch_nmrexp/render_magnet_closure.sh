#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=088f7b5afb9a3b8168fdd4eb5999a96231ead436
export MAGNET_CLOSURE_EXPECTED_SHA256=3290c13ecda5f57b2eedb744cbc8aacca9275449326cd89d4f4471c7a8e90d51
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=e6b84098edfa3de3464dc5fe387c8f6be779d747e6a754bef152a748bb14779a
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
