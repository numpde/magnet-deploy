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
export MAGNET_CLOSURE_EXPECTED_SHA256=5e14385015f876df81bdceecbd177db2a8bf0612d0172d4b66801c589a14d63a
export MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256=770e8253537dbd225c74a3520b94b62608d3af141ed17ad20df648bf60a273e1
export MAGNET_CLOSURE_EXPECTED_ARTIFACTS_SHA256=c5b260495d97e6e47a06e916c9cc39f8c23130635ca83b5e7d826dce59012996
export MAGNET_CLOSURE_ARTIFACTS_PATH="$MODEL_ROOT/runner/checkpoint-artifacts.sha256"

exec "$REPO_ROOT/scripts/render-magnet-closure.sh" "$@"
