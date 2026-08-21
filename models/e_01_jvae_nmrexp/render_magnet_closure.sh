#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=645f8caa0b52de0bb648b157e16667c8a29e12df
export MAGNET_CLOSURE_EXPECTED_SHA256=f35e2a047c300d8cdd025c55a21b2d0970233e040de262ae81b8213632fed602
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=7ae8b144163d4075f2f49289027235bba8eb61409a1b4a5ccc3c2c6430c838ea
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
