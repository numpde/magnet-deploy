#!/usr/bin/env bash
# Bind G01's reviewed inference source and vocabulary leaves to the shared
# renderer, following E02. The isolated branch is a fetch hint only; the full
# commit and selected byte identities remain the source authority.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=g01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=ab26679ec41ef4a471518583f017bd204625f2bf
export MAGNET_CLOSURE_FETCH_REF=g01-serving-deployment-20261011-c2ydCY
export MAGNET_CLOSURE_EXPECTED_SHA256=652b5c0ffaa54de0f10e948b6e072429b6e1a5dc8619ecee647dda057911595b
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=653f339c1b04f87dc76417ecbd3aa49f7a6a6e799b3862eef9f272c8b06d4135
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
