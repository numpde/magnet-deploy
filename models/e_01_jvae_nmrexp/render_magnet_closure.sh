#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=bde0e5a0f864a10808e12cca5f40e3e19cf1658d
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=18c6d208f59d5065f44fcb3bebbd71606e55e166b957c739d22a0324d0f5b2bb
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=11f08caa96f04a02855e21aec9901c85dfd181429b2a509e1f344b1a0b2564ee
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
