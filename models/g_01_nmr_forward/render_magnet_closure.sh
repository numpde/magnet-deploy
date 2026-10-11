#!/usr/bin/env bash
# Bind G01's reviewed inference source and vocabulary leaves to the shared
# renderer, following E02. The isolated branch is a fetch hint only; the full
# commit and selected byte identities remain the source authority.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=g01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=07353ba638665794f453eb5fd81a948c7c910826
export MAGNET_CLOSURE_FETCH_REF=g01-serving-deployment-20261011-c2ydCY
export MAGNET_CLOSURE_EXPECTED_SHA256=0189ecdf67965459870d2240bc76dfe1a025a2a2fc4465c1f16bdf1e472bbe47
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=0e9a9a9f8b4ce522e0b758623c1ab308693ab9b485e3e4984f3538fe38524cd5
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
