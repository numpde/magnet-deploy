#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=dd16d0288619c765e806ef14a52663cd236bc7cb
export MAGNET_CLOSURE_EXPECTED_SHA256=ee8046fc0e3feb000ff22d31792ca4f6feb7f64631ac48d1fe870822fb898044
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=5c232abb65534e23eac7e6165f0f3f3cc26880ccd9a8ee63d606ceec8e099945
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
