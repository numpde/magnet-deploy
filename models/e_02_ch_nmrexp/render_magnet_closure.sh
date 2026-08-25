#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=cf143dc51e60c81279f0ad0b95821e0159f770c7
export MAGNET_CLOSURE_EXPECTED_SHA256=683ac2d18ab71adf8239936f810f809071f934266fc896f8ff430b7545d38720
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=c5ba6ea111f2ad228a045b6f8afd9645fd75b631c9cfd94698988dfc6430d108
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
