#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=5a75fd8958a5b0863308ca75cb444981e1e03381
export MAGNET_CLOSURE_EXPECTED_SHA256=ae1fd8d5467f0b175b896480b9652d7d00ad12818e667473bcb1ca9a55720f6f
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=3098fea570cb310c8d22ea19b6c37b463de5cde8c51f9a1d6b841e1ca655831f
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
