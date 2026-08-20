#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=79c2bcfef60b2fd7a69d5677298269b7ec37c07d
export MAGNET_CLOSURE_EXPECTED_SHA256=a9db8a7613f4993c77b3d5a5aa3c1a3083e537d45f8f1539d4ab73bebc45fbb5
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=9156ab38847ed177e6890c732803a3da628205eb6da9fbb38f5d9f6b5578b68a
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
