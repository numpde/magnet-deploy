#!/usr/bin/env bash
# Bind G01's reviewed inference source and vocabulary leaves to the shared
# renderer, following E02. The isolated branch is a fetch hint only; the full
# commit and selected byte identities remain the source authority.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=g01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=92fefc3a2fc2fd4ee1c8e42dec348ddc4f3cf410
export MAGNET_CLOSURE_FETCH_REF=g01-serving-deployment-20261011-c2ydCY
export MAGNET_CLOSURE_EXPECTED_SHA256=e007cc905b32a3ef67099807001a282b57ea2ab2427aa091201a8bfde1157b5b
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=f5d855c50c80ae38cb18c203e408ddd5ad0ee332f749d71be0befbb44044d96a
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
