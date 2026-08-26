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
export MAGNET_CLOSURE_EXPECTED_SHA256=40e9a2332e3ed658d2f312c5e6b5cb27cf1a890850e103462789b9f46ed9b64e
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=4382ebce49a4f2870dd80b408fac09c120386617a317e5352b4fab7bd8b2f617
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
