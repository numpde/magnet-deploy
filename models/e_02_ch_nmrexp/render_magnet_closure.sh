#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=43e20d2e24b473cf7d54b072b54c647aa9a0626e
export MAGNET_CLOSURE_EXPECTED_SHA256=fb4de4efb0c3bb50cc93ec96a9e61fc6d8e637414c70f5b318e3dd1668e8c7fc
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=0dc87d4d7919013350c3c5ecad3a8c6eb950a3244d054a2bf4214f960c875ef3
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
