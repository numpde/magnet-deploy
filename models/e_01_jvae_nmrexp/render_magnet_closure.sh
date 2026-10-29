#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=cc8f22025d28ecbc29d48bf7a9b3129af2b13943
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=07157898234aa77ea54cfe45b5be8848396ad166970f762824df2bbda715dd98
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=1f4e9cdf0cb4c138bafdf667400d8a4c83b999aa56b3dd5f167d8cb8a4bc40bd
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
