#!/usr/bin/env bash
# Bind E02's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e02
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=2d9d744699b916b86b39463f4dffe872e2e57e26
export MAGNET_CLOSURE_EXPECTED_SHA256=40c5a1a0a7288de8ed83d93f84e7e7b6ed99cf08a33e62fe9543639eb7622df7
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=c5ead63c7a2d413fca8edb3d8e2cdd11dcbedce2cef6e4981f2fbda481fb0c6d
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
