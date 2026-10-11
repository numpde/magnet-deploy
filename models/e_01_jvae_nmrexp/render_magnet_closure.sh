#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=088f7b5afb9a3b8168fdd4eb5999a96231ead436
export MAGNET_CLOSURE_FETCH_REF=main
export MAGNET_CLOSURE_EXPECTED_SHA256=639040121799c947dd857745d78237207b7423a99879b3237045620182babc0c
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=718338e3927355012bb20390558dc32a672d3119a4dac199300376d69edd3498
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
