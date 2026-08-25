#!/usr/bin/env bash
# Bind E01's reviewed Magnet revision and closure identities to the shared
# renderer. This wrapper, rather than deployment configuration, owns the model's
# source selection.
set -euo pipefail

readonly MODEL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly REPO_ROOT="$(realpath -e -- "$MODEL_ROOT/../..")"

export MAGNET_CLOSURE_MODEL_LABEL=e01
export MAGNET_CLOSURE_MODEL_ROOT="$MODEL_ROOT"
export MAGNET_CLOSURE_REVISION=12435fad4aa76b4a74ac296d4e9c4cae6d891299
export MAGNET_CLOSURE_EXPECTED_SHA256=799ddf7f5558d8646722cbba5aac8b09424af4ebe1f02ec2c7980cfb0fcd4156
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=64519295312f9ee2b40faa4993c495a3e13487e907b34d9e005472967a8744a9
export MAGNET_CLOSURE_SOURCE_MANIFEST_PATH="$MODEL_ROOT/magnet-closure.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
