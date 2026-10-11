#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=81db52dd6d2edc3a7a426cf9d71b505804342ad1
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=b5d00f55ecdfed5d746aa74f7ce572985b14ecb5c4a1b418c68bcc68640c2d8e
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=e8548666d96ac74d0923f597ebebcc7d5fbef5e9bcdc4b04726f469c92d9537c
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
