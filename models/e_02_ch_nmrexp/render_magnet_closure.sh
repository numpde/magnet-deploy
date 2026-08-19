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
export MAGNET_CLOSURE_EXPECTED_SHA256=fd49a69620f38ce84a2e1f14785bec3dc0ca6804c1e637e8a331da79c9b151b4
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=c364a6da2e955b32679f97d820505df0918634be334b3d471d6b4e86d35c5e0a
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
