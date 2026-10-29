#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=cc8f22025d28ecbc29d48bf7a9b3129af2b13943
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=4d0419c862cc3b7bf2bfffcb2e333e5f8b37545588ba6dbd04ad6af4325ef21f
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=a4c1b0fb452f200dac73179ccb12c317c99dd37d60237eeb2aefb0d743a62566
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
